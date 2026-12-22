package reconciler

import (
	"context"
	"os"
	"path/filepath"
	"testing"
	"time"

	"github.com/stretchr/testify/assert"
	"github.com/stretchr/testify/require"
	batchv1 "k8s.io/api/batch/v1"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/client-go/kubernetes/fake"

	"github.com/hami9/hamicloud/runtime/internal/store"
)

func TestSanitizeResourceName_Variants(t *testing.T) {
	assert.Equal(t, "my-app-name", sanitizeResourceName("my_app_name"))
	assert.Equal(t, "uppercase-name", sanitizeResourceName("UPPERCASE-NAME"))
	assert.Equal(t, "valid-123", sanitizeResourceName("---valid-123---"))
	assert.Equal(t, "workload", sanitizeResourceName("---"))
}

func TestKubeWorkloadRunner_DeployAndReadiness(t *testing.T) {
	ctx := context.Background()
	fakeClient := fake.NewSimpleClientset()
	ns := "test-ns"

	runner := NewKubeWorkloadRunner(fakeClient, ns, "")

	workload := &store.ClaimedWorkload{
		WorkspaceID:               "ws-123",
		WorkspaceSlug:             "my-team",
		ApplicationID:             "app-456",
		ApplicationSlug:           "web-frontend",
		ReleaseID:                 "rel-789",
		ReleaseNumber:             1,
		ImageDigest:               "registry.example.com/team/web:v1.0.0",
		Port:                      8080,
		HealthPath:                "/healthz",
		TargetGeneration:          1,
		DeterministicResourceName: "hc-svc-web-frontend-1",
	}

	// 1. Deploy
	uid, err := runner.Deploy(ctx, workload)
	require.NoError(t, err)
	assert.NotEmpty(t, uid)

	// Verify Deployment
	deploy, err := fakeClient.AppsV1().Deployments(ns).Get(ctx, "hc-svc-web-frontend-1", metav1.GetOptions{})
	require.NoError(t, err)
	assert.Equal(t, "hc-svc-web-frontend-1", deploy.Name)
	assert.Equal(t, "registry.example.com/team/web:v1.0.0", deploy.Spec.Template.Spec.Containers[0].Image)
	assert.Equal(t, int32(8080), deploy.Spec.Template.Spec.Containers[0].Ports[0].ContainerPort)
	assert.NotNil(t, deploy.Spec.Template.Spec.Containers[0].ReadinessProbe)
	assert.Equal(t, "/healthz", deploy.Spec.Template.Spec.Containers[0].ReadinessProbe.HTTPGet.Path)

	// Verify Service
	svc, err := fakeClient.CoreV1().Services(ns).Get(ctx, "hc-svc-web-frontend-1", metav1.GetOptions{})
	require.NoError(t, err)
	assert.Equal(t, "hc-svc-web-frontend-1", svc.Name)
	assert.Equal(t, int32(8080), svc.Spec.Ports[0].Port)

	// 2. Check Readiness initially (not ready)
	ready, reason, err := runner.CheckReadiness(ctx, workload)
	require.NoError(t, err)
	assert.False(t, ready)
	assert.Contains(t, reason, "waiting for ready replicas")

	// 3. Update Deployment to Ready
	deploy.Status.ReadyReplicas = 1
	_, err = fakeClient.AppsV1().Deployments(ns).Update(ctx, deploy, metav1.UpdateOptions{})
	require.NoError(t, err)

	ready, reason, err = runner.CheckReadiness(ctx, workload)
	require.NoError(t, err)
	assert.True(t, ready)
	assert.Empty(t, reason)

	// 4. Teardown
	err = runner.Teardown(ctx, workload)
	require.NoError(t, err)

	_, err = fakeClient.AppsV1().Deployments(ns).Get(ctx, "hc-svc-web-frontend-1", metav1.GetOptions{})
	assert.Error(t, err)
	_, err = fakeClient.CoreV1().Services(ns).Get(ctx, "hc-svc-web-frontend-1", metav1.GetOptions{})
	assert.Error(t, err)
}

func TestKubeWorkloadRunner_WithIngress(t *testing.T) {
	ctx := context.Background()
	fakeClient := fake.NewSimpleClientset()
	ns := "test-ns"

	runner := NewKubeWorkloadRunner(fakeClient, ns, "hamicloud.local")

	workload := &store.ClaimedWorkload{
		WorkspaceID:               "ws-123",
		WorkspaceSlug:             "prod-team",
		ApplicationID:             "app-456",
		ApplicationSlug:           "api-gateway",
		ReleaseID:                 "rel-789",
		ImageDigest:               "registry.example.com/api:v1",
		Port:                      3000,
		TargetGeneration:          1,
		DeterministicResourceName: "hc-svc-api-gateway-1",
	}

	_, err := runner.Deploy(ctx, workload)
	require.NoError(t, err)

	ing, err := fakeClient.NetworkingV1().Ingresses(ns).Get(ctx, "hc-svc-api-gateway-1", metav1.GetOptions{})
	require.NoError(t, err)
	assert.Equal(t, "api-gateway.prod-team.hamicloud.local", ing.Spec.Rules[0].Host)
	assert.Equal(t, int32(3000), ing.Spec.Rules[0].HTTP.Paths[0].Backend.Service.Port.Number)

	err = runner.Teardown(ctx, workload)
	require.NoError(t, err)

	_, err = fakeClient.NetworkingV1().Ingresses(ns).Get(ctx, "hc-svc-api-gateway-1", metav1.GetOptions{})
	assert.Error(t, err)
}

func TestKubeJobTaskRunner_Success(t *testing.T) {
	ctx := context.Background()
	fakeClient := fake.NewSimpleClientset()
	ns := "test-ns"
	artifactsDir := t.TempDir()

	runner, err := NewKubeJobTaskRunner(fakeClient, ns, artifactsDir)
	require.NoError(t, err)
	runner.pollInterval = 10 * time.Millisecond

	workload := &store.ClaimedJobWorkload{
		JobID:                     "job-999",
		WorkspaceID:               "ws-111",
		JobName:                   "data-sync",
		ImageDigest:               "registry.example.com/data:v1",
		CommandArgs:               []string{"python", "sync.py"},
		EnvVars:                   map[string]string{"ENV_A": "VAL_A"},
		AttemptNumber:             1,
		DeterministicResourceName: "hc-job-job-999-1",
	}

	// In background, simulate Kubernetes marking the job succeeded
	go func() {
		time.Sleep(50 * time.Millisecond)
		job, getErr := fakeClient.BatchV1().Jobs(ns).Get(ctx, "hc-job-job-999-1", metav1.GetOptions{})
		if getErr == nil {
			job.Status.Succeeded = 1
			_, _ = fakeClient.BatchV1().Jobs(ns).Update(ctx, job, metav1.UpdateOptions{})
		}
	}()

	exitCode, reason, err := runner.RunJob(ctx, workload)
	require.NoError(t, err)
	assert.Equal(t, 0, exitCode)
	assert.Empty(t, reason)

	// Verify artifact directory was created
	expectedArtifact := filepath.Join(artifactsDir, "ws-111", "job-999", "output.txt")
	_, statErr := os.Stat(expectedArtifact)
	assert.NoError(t, statErr)
}

func TestKubeJobTaskRunner_Failure(t *testing.T) {
	ctx := context.Background()
	fakeClient := fake.NewSimpleClientset()
	ns := "test-ns"
	artifactsDir := t.TempDir()

	runner, err := NewKubeJobTaskRunner(fakeClient, ns, artifactsDir)
	require.NoError(t, err)
	runner.pollInterval = 10 * time.Millisecond

	workload := &store.ClaimedJobWorkload{
		JobID:                     "job-fail-1",
		WorkspaceID:               "ws-111",
		JobName:                   "failing-task",
		ImageDigest:               "registry.example.com/fail:v1",
		CommandArgs:               []string{"sh", "-c", "exit 42"},
		AttemptNumber:             1,
		DeterministicResourceName: "hc-job-job-fail-1",
	}

	go func() {
		time.Sleep(50 * time.Millisecond)
		// Create pod with termination exit code 42
		pod := &corev1.Pod{
			ObjectMeta: metav1.ObjectMeta{
				Name:      "hc-job-job-fail-1-pod-x",
				Namespace: ns,
				Labels: map[string]string{
					"app.kubernetes.io/instance": "hc-job-job-fail-1",
				},
			},
			Status: corev1.PodStatus{
				ContainerStatuses: []corev1.ContainerStatus{{
					State: corev1.ContainerState{
						Terminated: &corev1.ContainerStateTerminated{
							ExitCode: 42,
							Reason:   "Error",
						},
					},
				}},
			},
		}
		_, _ = fakeClient.CoreV1().Pods(ns).Create(ctx, pod, metav1.CreateOptions{})

		job, getErr := fakeClient.BatchV1().Jobs(ns).Get(ctx, "hc-job-job-fail-1", metav1.GetOptions{})
		if getErr == nil {
			job.Status.Failed = 1
			job.Status.Conditions = []batchv1.JobCondition{{
				Type:    batchv1.JobFailed,
				Status:  corev1.ConditionTrue,
				Reason:  "BackoffLimitExceeded",
				Message: "Job has reached the specified backoff limit",
			}}
			_, _ = fakeClient.BatchV1().Jobs(ns).Update(ctx, job, metav1.UpdateOptions{})
		}
	}()

	exitCode, reason, err := runner.RunJob(ctx, workload)
	require.NoError(t, err)
	assert.Equal(t, 42, exitCode)
	assert.Contains(t, reason, "42")
}

func TestKubeJobTaskRunner_Timeout(t *testing.T) {
	ctx := context.Background()
	fakeClient := fake.NewSimpleClientset()
	ns := "test-ns"
	artifactsDir := t.TempDir()

	runner, err := NewKubeJobTaskRunner(fakeClient, ns, artifactsDir)
	require.NoError(t, err)
	runner.pollInterval = 10 * time.Millisecond

	workload := &store.ClaimedJobWorkload{
		JobID:                     "job-timeout-1",
		WorkspaceID:               "ws-111",
		JobName:                   "slow-task",
		ImageDigest:               "registry.example.com/slow:v1",
		CommandArgs:               []string{"sleep", "100"},
		TimeoutSeconds:            1, // 1 second timeout
		AttemptNumber:             1,
		DeterministicResourceName: "hc-job-job-timeout-1",
	}

	exitCode, reason, err := runner.RunJob(ctx, workload)
	assert.Error(t, err)
	assert.Equal(t, -1, exitCode)
	assert.Contains(t, reason, "timed out")
}

func TestKubeWorkloadRunner_TeardownSupersededGenerations(t *testing.T) {
	ctx := context.Background()
	fakeClient := fake.NewSimpleClientset()
	ns := "test-ns"

	runner := NewKubeWorkloadRunner(fakeClient, ns, "hamicloud.local")

	appID := "app-uuid-1234"
	appSlug := "my-service"

	workloadGen1 := &store.ClaimedWorkload{
		WorkspaceID:               "ws-1",
		WorkspaceSlug:             "team",
		ApplicationID:             appID,
		ApplicationSlug:           appSlug,
		ReleaseID:                 "rel-1",
		ReleaseNumber:             1,
		ImageDigest:               "registry.example.com/app:v1",
		Port:                      8080,
		TargetGeneration:          1,
		DeterministicResourceName: "hc-svc-" + appID + "-1",
	}

	workloadGen2 := &store.ClaimedWorkload{
		WorkspaceID:               "ws-1",
		WorkspaceSlug:             "team",
		ApplicationID:             appID,
		ApplicationSlug:           appSlug,
		ReleaseID:                 "rel-2",
		ReleaseNumber:             2,
		ImageDigest:               "registry.example.com/app:v2",
		Port:                      8080,
		TargetGeneration:          2,
		DeterministicResourceName: "hc-svc-" + appID + "-2",
	}

	// Deploy generation 1
	_, err := runner.Deploy(ctx, workloadGen1)
	require.NoError(t, err)

	// Deploy generation 2
	_, err = runner.Deploy(ctx, workloadGen2)
	require.NoError(t, err)

	// Both deployments exist in cluster
	d1, err := fakeClient.AppsV1().Deployments(ns).Get(ctx, "hc-svc-"+appID+"-1", metav1.GetOptions{})
	require.NoError(t, err)
	assert.Equal(t, "hc-svc-"+appID+"-1", d1.Name)

	d2, err := fakeClient.AppsV1().Deployments(ns).Get(ctx, "hc-svc-"+appID+"-2", metav1.GetOptions{})
	require.NoError(t, err)
	assert.Equal(t, "hc-svc-"+appID+"-2", d2.Name)

	// Call TeardownSupersededGenerations for generation 2
	err = runner.TeardownSupersededGenerations(ctx, appID, 2)
	require.NoError(t, err)

	// Generation 1 must be deleted
	_, err = fakeClient.AppsV1().Deployments(ns).Get(ctx, "hc-svc-"+appID+"-1", metav1.GetOptions{})
	assert.Error(t, err, "older generation 1 must be deleted")

	// Generation 2 must still exist
	d2After, err := fakeClient.AppsV1().Deployments(ns).Get(ctx, "hc-svc-"+appID+"-2", metav1.GetOptions{})
	require.NoError(t, err, "current generation 2 must survive teardown")
	assert.Equal(t, "hc-svc-"+appID+"-2", d2After.Name)
}

func TestKubeWorkloadRunner_WorkspaceIsolation_NetworkPolicyAndSecurityContext(t *testing.T) {
	ctx := context.Background()
	fakeClient := fake.NewSimpleClientset()
	ns := "test-ns"

	runner := NewKubeWorkloadRunner(fakeClient, ns, "hamicloud.local")

	wsA := "ws-tenant-alpha"
	wsB := "ws-tenant-beta"

	workloadA := &store.ClaimedWorkload{
		WorkspaceID:               wsA,
		WorkspaceSlug:             "alpha",
		ApplicationID:             "app-alpha",
		ApplicationSlug:           "alpha-api",
		ReleaseID:                 "rel-a1",
		ReleaseNumber:             1,
		ImageDigest:               "registry.example.com/alpha:v1",
		Port:                      8080,
		TargetGeneration:          1,
		DeterministicResourceName: "hc-svc-app-alpha-1",
	}
	workloadB := &store.ClaimedWorkload{
		WorkspaceID:               wsB,
		WorkspaceSlug:             "beta",
		ApplicationID:             "app-beta",
		ApplicationSlug:           "beta-api",
		ReleaseID:                 "rel-b1",
		ReleaseNumber:             1,
		ImageDigest:               "registry.example.com/beta:v1",
		Port:                      8080,
		TargetGeneration:          1,
		DeterministicResourceName: "hc-svc-app-beta-1",
	}

	_, err := runner.Deploy(ctx, workloadA)
	require.NoError(t, err)
	_, err = runner.Deploy(ctx, workloadB)
	require.NoError(t, err)

	// 1. Verify NetworkPolicy created for Workspace A and Workspace B isolating pods by hamicloud.io/workspace-id
	npA, err := fakeClient.NetworkingV1().NetworkPolicies(ns).Get(ctx, "hc-netpol-"+wsA, metav1.GetOptions{})
	require.NoError(t, err)
	assert.Equal(t, wsA, npA.Spec.PodSelector.MatchLabels["hamicloud.io/workspace-id"])
	require.NotEmpty(t, npA.Spec.Ingress)
	assert.Equal(t, wsA, npA.Spec.Ingress[0].From[0].PodSelector.MatchLabels["hamicloud.io/workspace-id"])
	require.NotEmpty(t, npA.Spec.Egress)
	assert.Equal(t, wsA, npA.Spec.Egress[0].To[0].PodSelector.MatchLabels["hamicloud.io/workspace-id"])

	npB, err := fakeClient.NetworkingV1().NetworkPolicies(ns).Get(ctx, "hc-netpol-"+wsB, metav1.GetOptions{})
	require.NoError(t, err)
	assert.Equal(t, wsB, npB.Spec.PodSelector.MatchLabels["hamicloud.io/workspace-id"])

	// 2. Verify LimitRange exists in namespace
	lr, err := fakeClient.CoreV1().LimitRanges(ns).Get(ctx, "hc-workload-limits", metav1.GetOptions{})
	require.NoError(t, err)
	require.Len(t, lr.Spec.Limits, 1)

	// 3. Verify hardened container SecurityContext and PodSecurityContext on deployed service pods
	deployA, err := fakeClient.AppsV1().Deployments(ns).Get(ctx, "hc-svc-app-alpha-1", metav1.GetOptions{})
	require.NoError(t, err)

	podSpec := deployA.Spec.Template.Spec
	require.NotNil(t, podSpec.AutomountServiceAccountToken)
	assert.False(t, *podSpec.AutomountServiceAccountToken)
	require.NotNil(t, podSpec.SecurityContext)
	require.NotNil(t, podSpec.SecurityContext.SeccompProfile)
	assert.Equal(t, corev1.SeccompProfileTypeRuntimeDefault, podSpec.SecurityContext.SeccompProfile.Type)

	sc := podSpec.Containers[0].SecurityContext
	require.NotNil(t, sc)
	require.NotNil(t, sc.AllowPrivilegeEscalation)
	assert.False(t, *sc.AllowPrivilegeEscalation)
	require.NotNil(t, sc.Capabilities)
	assert.Contains(t, sc.Capabilities.Drop, corev1.Capability("ALL"))
	assert.Equal(t, []corev1.Capability{"NET_BIND_SERVICE"}, sc.Capabilities.Add)
	require.NotNil(t, sc.SeccompProfile)
	assert.Equal(t, corev1.SeccompProfileTypeRuntimeDefault, sc.SeccompProfile.Type)
}

func TestKubeWorkloadRunner_WorkloadSecurity_RunAsNonRootConfigurable(t *testing.T) {
	// 1. Explicit WORKLOAD_RUN_AS_NON_ROOT=true
	t.Run("explicit true", func(t *testing.T) {
		t.Setenv("WORKLOAD_RUN_AS_NON_ROOT", "true")

		psc := workloadPodSecurityContext()
		require.NotNil(t, psc.RunAsNonRoot)
		assert.True(t, *psc.RunAsNonRoot)

		csc := hardenedContainerSecurityContext()
		require.NotNil(t, csc.RunAsNonRoot)
		assert.True(t, *csc.RunAsNonRoot)
	})

	// 2. Default in production is true
	t.Run("production default is true", func(t *testing.T) {
		t.Setenv("WORKLOAD_RUN_AS_NON_ROOT", "")
		t.Setenv("ENVIRONMENT", "production")

		psc := workloadPodSecurityContext()
		require.NotNil(t, psc.RunAsNonRoot)
		assert.True(t, *psc.RunAsNonRoot)

		csc := hardenedContainerSecurityContext()
		require.NotNil(t, csc.RunAsNonRoot)
		assert.True(t, *csc.RunAsNonRoot)
	})

	// 3. Default in development is false
	t.Run("development default is false", func(t *testing.T) {
		t.Setenv("WORKLOAD_RUN_AS_NON_ROOT", "")
		t.Setenv("ENVIRONMENT", "development")

		psc := workloadPodSecurityContext()
		assert.Nil(t, psc.RunAsNonRoot)

		csc := hardenedContainerSecurityContext()
		assert.Nil(t, csc.RunAsNonRoot)
	})

	// 4. Explicit false in production overrides default
	t.Run("explicit false overrides production", func(t *testing.T) {
		t.Setenv("WORKLOAD_RUN_AS_NON_ROOT", "false")
		t.Setenv("ENVIRONMENT", "production")

		psc := workloadPodSecurityContext()
		assert.Nil(t, psc.RunAsNonRoot)

		csc := hardenedContainerSecurityContext()
		assert.Nil(t, csc.RunAsNonRoot)
	})

	// 5. Explicit true in development overrides default
	t.Run("explicit true overrides development", func(t *testing.T) {
		t.Setenv("WORKLOAD_RUN_AS_NON_ROOT", "true")
		t.Setenv("ENVIRONMENT", "development")

		psc := workloadPodSecurityContext()
		require.NotNil(t, psc.RunAsNonRoot)
		assert.True(t, *psc.RunAsNonRoot)

		csc := hardenedContainerSecurityContext()
		require.NotNil(t, csc.RunAsNonRoot)
		assert.True(t, *csc.RunAsNonRoot)
	})
}

func TestKubeWorkloadRunner_DeployResolvesSecretEnv(t *testing.T) {
	ctx := context.Background()
	fakeClient := fake.NewSimpleClientset()
	ns := "test-ns"

	runner := NewKubeWorkloadRunner(fakeClient, ns, "")
	runner.SetSecretResolver(NewEnvSecretResolver(
		fakeSecretLookup{values: map[string]string{
			testSecretWorkspace + "/API_TOKEN": testSecretToken,
		}},
		testSecretKey,
	))

	workload := &store.ClaimedWorkload{
		WorkspaceID:               testSecretWorkspace,
		WorkspaceSlug:             "my-team",
		ApplicationID:             "app-456",
		ApplicationSlug:           "web-frontend",
		ReleaseID:                 "rel-789",
		ReleaseNumber:             1,
		ImageDigest:               "registry.example.com/team/web:v1.0.0",
		Port:                      8080,
		HealthPath:                "/healthz",
		EnvVars:                   map[string]string{"TOKEN": "secret://API_TOKEN", "MODE": "plain"},
		TargetGeneration:          1,
		DeterministicResourceName: "hc-svc-web-frontend-1",
	}

	_, err := runner.Deploy(ctx, workload)
	require.NoError(t, err)

	deploy, err := fakeClient.AppsV1().Deployments(ns).Get(ctx, "hc-svc-web-frontend-1", metav1.GetOptions{})
	require.NoError(t, err)
	env := map[string]string{}
	for _, entry := range deploy.Spec.Template.Spec.Containers[0].Env {
		env[entry.Name] = entry.Value
	}
	assert.Equal(t, map[string]string{"MODE": "plain", "TOKEN": testSecretPlaintext}, env)
}

func TestKubeWorkloadRunner_DeployMissingSecretFails(t *testing.T) {
	ctx := context.Background()
	fakeClient := fake.NewSimpleClientset()
	ns := "test-ns"

	runner := NewKubeWorkloadRunner(fakeClient, ns, "")
	runner.SetSecretResolver(NewEnvSecretResolver(
		fakeSecretLookup{values: map[string]string{}},
		testSecretKey,
	))

	workload := &store.ClaimedWorkload{
		WorkspaceID:               testSecretWorkspace,
		WorkspaceSlug:             "my-team",
		ApplicationID:             "app-456",
		ApplicationSlug:           "web-frontend",
		ReleaseID:                 "rel-789",
		ReleaseNumber:             1,
		ImageDigest:               "registry.example.com/team/web:v1.0.0",
		Port:                      8080,
		HealthPath:                "/healthz",
		EnvVars:                   map[string]string{"TOKEN": "secret://API_TOKEN"},
		TargetGeneration:          1,
		DeterministicResourceName: "hc-svc-web-frontend-1",
	}

	_, err := runner.Deploy(ctx, workload)
	require.Error(t, err)
	assert.Contains(t, err.Error(), "API_TOKEN")
	assert.NotContains(t, err.Error(), testSecretPlaintext)

	// Nothing was created: the literal reference never reaches a pod.
	_, getErr := fakeClient.AppsV1().Deployments(ns).Get(ctx, "hc-svc-web-frontend-1", metav1.GetOptions{})
	assert.Error(t, getErr)
}

func TestKubeWorkloadRunner_DeployPlainEnvWithoutResolver(t *testing.T) {
	ctx := context.Background()
	fakeClient := fake.NewSimpleClientset()
	ns := "test-ns"

	runner := NewKubeWorkloadRunner(fakeClient, ns, "")
	workload := &store.ClaimedWorkload{
		WorkspaceID:               "ws-123",
		WorkspaceSlug:             "my-team",
		ApplicationID:             "app-456",
		ApplicationSlug:           "web-frontend",
		ReleaseID:                 "rel-789",
		ReleaseNumber:             1,
		ImageDigest:               "registry.example.com/team/web:v1.0.0",
		Port:                      8080,
		HealthPath:                "/healthz",
		EnvVars:                   map[string]string{"MODE": "plain"},
		TargetGeneration:          1,
		DeterministicResourceName: "hc-svc-web-frontend-1",
	}

	_, err := runner.Deploy(ctx, workload)
	require.NoError(t, err)

	deploy, err := fakeClient.AppsV1().Deployments(ns).Get(ctx, "hc-svc-web-frontend-1", metav1.GetOptions{})
	require.NoError(t, err)
	require.Len(t, deploy.Spec.Template.Spec.Containers[0].Env, 1)
	assert.Equal(t, "MODE", deploy.Spec.Template.Spec.Containers[0].Env[0].Name)
	assert.Equal(t, "plain", deploy.Spec.Template.Spec.Containers[0].Env[0].Value)
}

func TestHTTPProbeRunner_DeployMissingSecretFails(t *testing.T) {
	runner, err := NewHTTPProbeRunner("development", "127.0.0.1")
	require.NoError(t, err)
	runner.SetSecretResolver(NewEnvSecretResolver(
		fakeSecretLookup{values: map[string]string{}},
		testSecretKey,
	))

	_, err = runner.Deploy(context.Background(), &store.ClaimedWorkload{
		WorkspaceID:               testSecretWorkspace,
		EnvVars:                   map[string]string{"TOKEN": "secret://API_TOKEN"},
		DeterministicResourceName: "hc-svc-web-frontend-1",
	})
	require.Error(t, err)
	assert.Contains(t, err.Error(), "API_TOKEN")
}
