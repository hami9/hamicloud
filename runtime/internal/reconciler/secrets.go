package reconciler

import (
	"context"
	"crypto/aes"
	"crypto/cipher"
	"crypto/hmac"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"errors"
	"fmt"
	"os"
	"regexp"
	"sort"
	"strings"

	"github.com/hami9/hamicloud/runtime/internal/store"
)

// Workload env vars may reference a workspace secret with a value of exactly
// "secret://NAME". The reference is what is stored in the database; the
// value is decrypted here, at workload start, and never logged. This is
// the Go side of the v2 scheme in apps/api/app/core/crypto.py.
const (
	secretRefPrefix   = "secret://"
	secretContext     = "hamicloud/workspace-secret/v2"
	secretNonceBytes  = 12
	secretTagBytes    = 16
	retiredSecretKey  = "861009ec" + "4d599fab1f40abc76e6f8988"
	secretKeyEnvVar   = "SECRET_ENCRYPTION_KEY"
	secretNameMaxSize = 100
)

var (
	secretNamePattern = regexp.MustCompile(`^[A-Z0-9_]{1,100}$`)
	secretKeyPattern  = regexp.MustCompile(`^[A-Za-z0-9_-]{43}=?$`)
)

// SecretLookup loads the encrypted value of one workspace secret.
type SecretLookup interface {
	GetWorkspaceSecretEncryptedValue(ctx context.Context, workspaceID, name string) (string, error)
}

// EnvSecretResolver turns secret://NAME env values into decrypted values.
type EnvSecretResolver struct {
	lookup    SecretLookup
	masterKey []byte
	keyErr    error
}

// NewEnvSecretResolver builds a resolver from the encoded master key. A
// missing or invalid key is remembered and reported only if a workload
// actually references a secret, so plain env keeps working without the key.
func NewEnvSecretResolver(lookup SecretLookup, encodedKey string) *EnvSecretResolver {
	key, err := decodeSecretKey(encodedKey)
	return &EnvSecretResolver{lookup: lookup, masterKey: key, keyErr: err}
}

// NewEnvSecretResolverFromEnv reads the master key from SECRET_ENCRYPTION_KEY,
// the same variable the API uses.
func NewEnvSecretResolverFromEnv(lookup SecretLookup) *EnvSecretResolver {
	return NewEnvSecretResolver(lookup, os.Getenv(secretKeyEnvVar))
}

// ResolveEnv returns a copy of env with every secret reference replaced by
// its decrypted value. Plain values pass through unchanged. A malformed
// reference, a missing secret, a bad key, or a decryption failure is an
// error naming the secret; the literal reference is never left in place.
func (r *EnvSecretResolver) ResolveEnv(ctx context.Context, workspaceID string, env map[string]string) (map[string]string, error) {
	resolved := make(map[string]string, len(env))
	keys := make([]string, 0, len(env))
	for k := range env {
		keys = append(keys, k)
	}
	sort.Strings(keys)
	for _, k := range keys {
		v := env[k]
		name, isRef, err := parseSecretReference(v)
		if err != nil {
			return nil, fmt.Errorf("env var %q has a malformed secret reference; use secret://NAME where NAME uses only A-Z, 0-9 and _", k)
		}
		if !isRef {
			resolved[k] = v
			continue
		}
		value, err := r.resolveSecret(ctx, workspaceID, name)
		if err != nil {
			return nil, err
		}
		resolved[k] = value
	}
	return resolved, nil
}

func (r *EnvSecretResolver) resolveSecret(ctx context.Context, workspaceID, name string) (string, error) {
	if r == nil || r.lookup == nil {
		return "", fmt.Errorf("secret %q cannot be resolved: secret resolver is not configured", name)
	}
	if r.keyErr != nil {
		return "", fmt.Errorf("secret %q cannot be resolved: %s %v", name, secretKeyEnvVar, r.keyErr)
	}
	token, err := r.lookup.GetWorkspaceSecretEncryptedValue(ctx, workspaceID, name)
	if errors.Is(err, store.ErrSecretNotFound) {
		return "", fmt.Errorf("secret %q does not exist in this workspace", name)
	}
	if err != nil {
		return "", fmt.Errorf("load secret %q: %w", name, err)
	}
	value, err := decryptWorkspaceSecret(r.masterKey, token, workspaceID, name)
	if err != nil {
		return "", fmt.Errorf("decrypt secret %q: %w", name, err)
	}
	return value, nil
}

// parseSecretReference reports whether value is a secret reference and, if
// so, the secret name. A value starting with secret:// that is not exactly
// secret://NAME is an error.
func parseSecretReference(value string) (string, bool, error) {
	if !strings.HasPrefix(value, secretRefPrefix) {
		return "", false, nil
	}
	name := strings.TrimPrefix(value, secretRefPrefix)
	if len(name) > secretNameMaxSize || !secretNamePattern.MatchString(name) {
		return "", true, errors.New("malformed secret reference")
	}
	return name, true, nil
}

// decodeSecretKey mirrors decode_secret_key + validate_active_key in
// apps/api/app/core/secret_keys.py: 32 bytes as canonical URL-safe Base64,
// and never the retired sample key.
func decodeSecretKey(value string) ([]byte, error) {
	if value == "" {
		return nil, errors.New("is required")
	}
	if !secretKeyPattern.MatchString(value) {
		return nil, errors.New("must be 32 bytes encoded as canonical URL-safe Base64")
	}
	unpadded := strings.TrimSuffix(value, "=")
	key, err := base64.RawURLEncoding.DecodeString(unpadded)
	if err != nil || len(key) != 32 {
		return nil, errors.New("must be 32 bytes encoded as canonical URL-safe Base64")
	}
	if base64.RawURLEncoding.EncodeToString(key) != unpadded {
		return nil, errors.New("must be 32 bytes encoded as canonical URL-safe Base64")
	}
	if secretKeyID(key) == retiredSecretKey {
		return nil, errors.New("must not use the retired sample key")
	}
	return key, nil
}

func secretKeyID(key []byte) string {
	sum := sha256.Sum256(key)
	return hex.EncodeToString(sum[:16])
}

// decryptWorkspaceSecret decrypts a v2 token exactly as
// WorkspaceSecretCipher.decrypt does in crypto.py.
func decryptWorkspaceSecret(masterKey []byte, token, workspaceID, secretName string) (string, error) {
	keyID := secretKeyID(masterKey)
	prefix := "v2:" + keyID + ":"
	if !strings.HasPrefix(token, prefix) {
		return "", errors.New("unsupported encrypted secret format or key ID")
	}
	raw, err := decodeSecretPayload(strings.TrimPrefix(token, prefix))
	if err != nil {
		return "", err
	}
	if len(raw) < secretNonceBytes+secretTagBytes {
		return "", errors.New("encrypted secret payload is truncated")
	}
	workspaceBytes, err := parseWorkspaceUUID(workspaceID)
	if err != nil {
		return "", err
	}
	keyIDBytes, err := hex.DecodeString(keyID)
	if err != nil {
		return "", errors.New("invalid secret key ID")
	}
	aad := make([]byte, 0, len(secretContext)+1+len(keyIDBytes)+len(workspaceBytes)+len(secretName))
	aad = append(aad, secretContext...)
	aad = append(aad, 0)
	aad = append(aad, keyIDBytes...)
	aad = append(aad, workspaceBytes...)
	aad = append(aad, secretName...)

	workspaceKey := hkdfSHA256(masterKey, workspaceBytes, []byte(secretContext), 32)
	block, err := aes.NewCipher(workspaceKey)
	if err != nil {
		return "", errors.New("invalid AES-256 key length")
	}
	gcm, err := cipher.NewGCM(block)
	if err != nil {
		return "", err
	}
	plaintext, err := gcm.Open(nil, raw[:secretNonceBytes], raw[secretNonceBytes:], aad)
	if err != nil {
		return "", errors.New("encrypted secret authentication failed")
	}
	return string(plaintext), nil
}

func decodeSecretPayload(payload string) ([]byte, error) {
	raw, err := base64.RawURLEncoding.DecodeString(payload)
	if err != nil {
		raw, err = base64.URLEncoding.DecodeString(payload)
		if err != nil {
			return nil, errors.New("invalid Base64 secret payload")
		}
	}
	canonical := base64.URLEncoding.EncodeToString(raw)
	if payload != canonical && payload != strings.TrimRight(canonical, "=") {
		return nil, errors.New("invalid Base64 secret payload")
	}
	return raw, nil
}

func parseWorkspaceUUID(workspaceID string) ([]byte, error) {
	compact := strings.ReplaceAll(workspaceID, "-", "")
	raw, err := hex.DecodeString(compact)
	if err != nil || len(raw) != 16 {
		return nil, fmt.Errorf("invalid workspace ID %q", workspaceID)
	}
	return raw, nil
}

// hkdfSHA256 is HKDF (RFC 5869) with SHA-256, stdlib only.
func hkdfSHA256(secret, salt, info []byte, length int) []byte {
	if len(salt) == 0 {
		salt = make([]byte, sha256.Size)
	}
	extract := hmac.New(sha256.New, salt)
	extract.Write(secret)
	prk := extract.Sum(nil)

	var out, previous []byte
	for counter := byte(1); len(out) < length; counter++ {
		expand := hmac.New(sha256.New, prk)
		expand.Write(previous)
		expand.Write(info)
		expand.Write([]byte{counter})
		previous = expand.Sum(nil)
		out = append(out, previous...)
	}
	return out[:length]
}
