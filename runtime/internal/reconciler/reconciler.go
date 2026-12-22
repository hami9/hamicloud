package reconciler

import (
	"context"
	"fmt"
	"io"
	"log/slog"
	"net/http"
	"strings"
	"time"

	"github.com/hami9/hamicloud/runtime/internal/store"
)

// WorkloadRunner abstracts the physical infrastructure deployment and health verification.
type WorkloadRunner interface {
	Deploy(ctx context.Context, workload *store.ClaimedWorkload) (string, error)
	CheckReadiness(ctx context.Context, workload *store.ClaimedWorkload) (bool, string, error)
	Teardown(ctx context.Context, workload *store.ClaimedWorkload) error
	TeardownSupersededGenerations(ctx context.Context, applicationID string, currentGeneration int) error
}

// HTTPProbeRunner is a development-only runner that probes service readiness directly against localhost.
// It is NOT a security boundary, executes no container lifecycle management, and MUST NEVER be used outside ENVIRONMENT=development.
type HTTPProbeRunner struct {
	BaseHost   string
	HTTPClient *http.Client
	secrets    *EnvSecretResolver
}

// SetSecretResolver enables secret://NAME env references for app releases.
// This runner starts no process, but Deploy still resolves references so a
// missing secret or bad key fails the same way as in Kubernetes.
func (h *HTTPProbeRunner) SetSecretResolver(resolver *EnvSecretResolver) {
	h.secrets = resolver
}

func NewHTTPProbeRunner(env string, baseHost string) (*HTTPProbeRunner, error) {
	if env != "development" {
		return nil, fmt.Errorf("HTTPProbeRunner is forbidden when ENVIRONMENT=%q: local runners are development-only and require a real Kubernetes runner outside development", env)
	}
	if baseHost == "" {
		baseHost = "127.0.0.1"
	}
	return &HTTPProbeRunner{
		BaseHost: baseHost,
		HTTPClient: &http.Client{
			Timeout: 2 * time.Second,
		},
	}, nil
}

func (h *HTTPProbeRunner) Deploy(ctx context.Context, workload *store.ClaimedWorkload) (string, error) {
	if _, err := h.secrets.ResolveEnv(ctx, workload.WorkspaceID, workload.EnvVars); err != nil {
		return "", fmt.Errorf("resolve app secrets: %w", err)
	}
	// Resource UID matches deterministic name
	return workload.DeterministicResourceName, nil
}

func (h *HTTPProbeRunner) CheckReadiness(ctx context.Context, workload *store.ClaimedWorkload) (bool, string, error) {
	healthPath := workload.HealthPath
	if healthPath == "" {
		healthPath = "/"
	} else if !strings.HasPrefix(healthPath, "/") {
		healthPath = "/" + healthPath
	}

	targetURL := fmt.Sprintf("http://%s:%d%s", h.BaseHost, workload.Port, healthPath)
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, targetURL, nil)
	if err != nil {
		return false, fmt.Sprintf("failed to construct probe request: %v", err), nil
	}

	resp, err := h.HTTPClient.Do(req)
	if err != nil {
		return false, fmt.Sprintf("readiness probe failed on %s: %v", targetURL, err), nil
	}
	defer resp.Body.Close()
	_, _ = io.Copy(io.Discard, resp.Body)

	if resp.StatusCode >= 200 && resp.StatusCode < 300 {
		return true, "", nil
	}

	return false, fmt.Sprintf("readiness probe returned unhealthy HTTP status %d on %s", resp.StatusCode, targetURL), nil
}

func (h *HTTPProbeRunner) Teardown(ctx context.Context, workload *store.ClaimedWorkload) error {
	return nil
}

func (h *HTTPProbeRunner) TeardownSupersededGenerations(ctx context.Context, applicationID string, currentGeneration int) error {
	return nil
}

// ServiceStore abstracts persistence operations needed during service release reconciliation.
type ServiceStore interface {
	MarkReleaseHealthy(ctx context.Context, intentID, releaseID, appID, resourceUID string, leaseEpoch int) (bool, error)
	MarkReleaseFailed(ctx context.Context, intentID, releaseID, reason string, leaseEpoch int) error
}

type ServiceReconciler struct {
	store         ServiceStore
	runner        WorkloadRunner
	logger        *slog.Logger
	maxRetries    int
	retryInterval time.Duration
}

func NewServiceReconciler(st ServiceStore, runner WorkloadRunner, logger *slog.Logger) *ServiceReconciler {
	if logger == nil {
		logger = slog.Default()
	}
	return &ServiceReconciler{
		store:         st,
		runner:        runner,
		logger:        logger,
		maxRetries:    3,
		retryInterval: 500 * time.Millisecond,
	}
}

func (r *ServiceReconciler) SetRetryPolicy(maxRetries int, retryInterval time.Duration) {
	if maxRetries > 0 {
		r.maxRetries = maxRetries
	}
	if retryInterval > 0 {
		r.retryInterval = retryInterval
	}
}

func (r *ServiceReconciler) ReconcileOne(ctx context.Context, workload *store.ClaimedWorkload) error {
	r.logger.Info("Starting reconciliation for service release",
		"intent_id", workload.IntentID,
		"release_id", workload.ReleaseID,
		"app_slug", workload.ApplicationSlug,
		"port", workload.Port,
		"health_path", workload.HealthPath,
		"lease_epoch", workload.LeaseEpoch,
	)

	// 1. Deploy physical workload / ingress
	resUID, err := r.runner.Deploy(ctx, workload)
	if err != nil {
		reason := fmt.Sprintf("workload deployment failed: %v", err)
		r.logger.Error(reason, "release_id", workload.ReleaseID)
		cleanupCtx, cancel := context.WithTimeout(context.WithoutCancel(ctx), 15*time.Second)
		defer cancel()
		_ = r.runner.Teardown(cleanupCtx, workload)
		if markErr := r.store.MarkReleaseFailed(cleanupCtx, workload.IntentID, workload.ReleaseID, reason, workload.LeaseEpoch); markErr != nil {
			r.logger.Error("Failed to mark release failed", "error", markErr)
		}
		return err
	}

	// 2. Perform readiness probing with bounded retries
	var lastFailureReason string
	isReady := false

	for attempt := 1; attempt <= r.maxRetries; attempt++ {
		select {
		case <-ctx.Done():
			cleanupCtx, cancel := context.WithTimeout(context.WithoutCancel(ctx), 15*time.Second)
			defer cancel()
			_ = r.runner.Teardown(cleanupCtx, workload)
			_ = r.store.MarkReleaseFailed(cleanupCtx, workload.IntentID, workload.ReleaseID, fmt.Sprintf("reconciliation context cancelled: %v", ctx.Err()), workload.LeaseEpoch)
			return ctx.Err()
		default:
		}

		ready, failureReason, probeErr := r.runner.CheckReadiness(ctx, workload)
		if probeErr != nil {
			lastFailureReason = fmt.Sprintf("probe error: %v", probeErr)
		} else if ready {
			isReady = true
			break
		} else {
			lastFailureReason = failureReason
		}

		if attempt < r.maxRetries {
			select {
			case <-ctx.Done():
				cleanupCtx, cancel := context.WithTimeout(context.WithoutCancel(ctx), 15*time.Second)
				defer cancel()
				_ = r.runner.Teardown(cleanupCtx, workload)
				_ = r.store.MarkReleaseFailed(cleanupCtx, workload.IntentID, workload.ReleaseID, fmt.Sprintf("reconciliation context cancelled: %v", ctx.Err()), workload.LeaseEpoch)
				return ctx.Err()
			case <-time.After(r.retryInterval):
			}
		}
	}

	// 3. Update logical state in store based on outcome
	if isReady {
		r.logger.Info("Service release passed readiness probe. Marking HEALTHY.",
			"release_id", workload.ReleaseID,
			"app_id", workload.ApplicationID,
			"lease_epoch", workload.LeaseEpoch,
		)
		becameCurrent, err := r.store.MarkReleaseHealthy(ctx, workload.IntentID, workload.ReleaseID, workload.ApplicationID, resUID, workload.LeaseEpoch)
		if err != nil {
			r.logger.Error("Failed to mark release healthy in database", "error", err)
			return err
		}

		// Tear down older generations only when this release actually became the application's current release
		if becameCurrent {
			if tdErr := r.runner.TeardownSupersededGenerations(ctx, workload.ApplicationID, workload.TargetGeneration); tdErr != nil {
				r.logger.Warn("Failed to teardown older generation workload", "app_id", workload.ApplicationID, "generation", workload.TargetGeneration, "error", tdErr)
			}
		}
		return nil
	}

	// Invalid readiness detected - surface to user visibly
	r.logger.Warn("Service release failed readiness probe. Marking DEPLOY_FAILED.",
		"release_id", workload.ReleaseID,
		"reason", lastFailureReason,
		"lease_epoch", workload.LeaseEpoch,
	)
	cleanupCtx, cancel := context.WithTimeout(context.WithoutCancel(ctx), 15*time.Second)
	defer cancel()
	_ = r.runner.Teardown(cleanupCtx, workload)
	if err := r.store.MarkReleaseFailed(cleanupCtx, workload.IntentID, workload.ReleaseID, lastFailureReason, workload.LeaseEpoch); err != nil {
		r.logger.Error("Failed to mark release failed in database", "error", err)
		return err
	}

	return nil
}
