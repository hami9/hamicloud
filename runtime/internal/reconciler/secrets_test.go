package reconciler

import (
	"context"
	"encoding/base64"
	"errors"
	"strings"
	"testing"

	"github.com/stretchr/testify/assert"
	"github.com/stretchr/testify/require"

	"github.com/hami9/hamicloud/runtime/internal/store"
)

// Test vector generated with the Python implementation
// (apps/api/app/core/crypto.py WorkspaceSecretCipher): master key is the
// 32 bytes 0..31, workspace 11111111-2222-3333-4444-555555555555, secret
// name API_TOKEN, nonce 0..11, plaintext "s3cr3t-test-value".
var testSecretKey = func() string {
	key := make([]byte, 32)
	for i := range key {
		key[i] = byte(i)
	}
	return base64.StdEncoding.EncodeToString(key)
}()

const (
	testSecretWorkspace = "11111111-2222-3333-4444-555555555555"
	testSecretToken     = "v2:630dcd2966c4336691125448bbb25b4f:AAECAwQFBgcICQoL943o0_53VgZXELHQSB2FNEpoj0naVBYXPahVDT87mhkq"
	testSecretPlaintext = "s3cr3t-test-value"
)

type fakeSecretLookup struct {
	values map[string]string
	err    error
}

func (f fakeSecretLookup) GetWorkspaceSecretEncryptedValue(_ context.Context, workspaceID, name string) (string, error) {
	if f.err != nil {
		return "", f.err
	}
	token, ok := f.values[workspaceID+"/"+name]
	if !ok {
		return "", store.ErrSecretNotFound
	}
	return token, nil
}

func TestDecryptWorkspaceSecret_PythonVector(t *testing.T) {
	key, err := decodeSecretKey(testSecretKey)
	require.NoError(t, err)

	plaintext, err := decryptWorkspaceSecret(key, testSecretToken, testSecretWorkspace, "API_TOKEN")
	require.NoError(t, err)
	assert.Equal(t, testSecretPlaintext, plaintext)
}

func TestDecryptWorkspaceSecret_WrongWorkspaceNameOrKeyFails(t *testing.T) {
	key, err := decodeSecretKey(testSecretKey)
	require.NoError(t, err)

	_, err = decryptWorkspaceSecret(key, testSecretToken, "22222222-2222-3333-4444-555555555555", "API_TOKEN")
	assert.Error(t, err)

	_, err = decryptWorkspaceSecret(key, testSecretToken, testSecretWorkspace, "OTHER_TOKEN")
	assert.Error(t, err)

	otherKey := make([]byte, 32)
	for i := range otherKey {
		otherKey[i] = byte(255 - i)
	}
	_, err = decryptWorkspaceSecret(otherKey, testSecretToken, testSecretWorkspace, "API_TOKEN")
	assert.Error(t, err)

	_, err = decryptWorkspaceSecret(key, "v1:whatever", testSecretWorkspace, "API_TOKEN")
	assert.Error(t, err)
}

func TestResolveEnv_ReplacesReferenceAndKeepsPlainValues(t *testing.T) {
	lookup := fakeSecretLookup{values: map[string]string{
		testSecretWorkspace + "/API_TOKEN": testSecretToken,
	}}
	resolver := NewEnvSecretResolver(lookup, testSecretKey)

	resolved, err := resolver.ResolveEnv(context.Background(), testSecretWorkspace, map[string]string{
		"TOKEN": "secret://API_TOKEN",
		"MODE":  "plain-value",
	})
	require.NoError(t, err)
	assert.Equal(t, testSecretPlaintext, resolved["TOKEN"])
	assert.Equal(t, "plain-value", resolved["MODE"])
}

func TestResolveEnv_MissingSecretErrors(t *testing.T) {
	resolver := NewEnvSecretResolver(fakeSecretLookup{values: map[string]string{}}, testSecretKey)

	_, err := resolver.ResolveEnv(context.Background(), testSecretWorkspace, map[string]string{
		"TOKEN": "secret://MISSING_TOKEN",
	})
	require.Error(t, err)
	assert.Contains(t, err.Error(), "MISSING_TOKEN")
	assert.NotContains(t, err.Error(), testSecretPlaintext)
}

func TestResolveEnv_MalformedReferenceErrors(t *testing.T) {
	resolver := NewEnvSecretResolver(fakeSecretLookup{values: map[string]string{}}, testSecretKey)

	for _, value := range []string{
		"secret://",
		"secret://lower",
		"secret://HAS-DASH",
		"secret://API_TOKEN/extra",
		"secret://" + strings.Repeat("A", 101),
	} {
		_, err := resolver.ResolveEnv(context.Background(), testSecretWorkspace, map[string]string{
			"TOKEN": value,
		})
		assert.Error(t, err, "value %q must be rejected", value)
	}
}

func TestResolveEnv_MissingOrBadKeyErrorsOnlyForReferences(t *testing.T) {
	lookup := fakeSecretLookup{values: map[string]string{
		testSecretWorkspace + "/API_TOKEN": testSecretToken,
	}}
	for _, encoded := range []string{"", "not-a-key", "too-short"} {
		resolver := NewEnvSecretResolver(lookup, encoded)

		// Plain env vars keep working without a usable key.
		resolved, err := resolver.ResolveEnv(context.Background(), testSecretWorkspace, map[string]string{
			"MODE": "plain-value",
		})
		require.NoError(t, err)
		assert.Equal(t, "plain-value", resolved["MODE"])

		_, err = resolver.ResolveEnv(context.Background(), testSecretWorkspace, map[string]string{
			"TOKEN": "secret://API_TOKEN",
		})
		assert.Error(t, err, "key %q must not resolve secrets", encoded)
	}
}

func TestResolveEnv_NilResolverFailsClosedForReferences(t *testing.T) {
	var resolver *EnvSecretResolver

	resolved, err := resolver.ResolveEnv(context.Background(), testSecretWorkspace, map[string]string{
		"MODE": "plain-value",
	})
	require.NoError(t, err)
	assert.Equal(t, "plain-value", resolved["MODE"])

	_, err = resolver.ResolveEnv(context.Background(), testSecretWorkspace, map[string]string{
		"TOKEN": "secret://API_TOKEN",
	})
	require.Error(t, err)
	assert.Contains(t, err.Error(), "API_TOKEN")
}

func TestResolveEnv_LookupErrorIsWrapped(t *testing.T) {
	resolver := NewEnvSecretResolver(
		fakeSecretLookup{err: errors.New("database unavailable")},
		testSecretKey,
	)

	_, err := resolver.ResolveEnv(context.Background(), testSecretWorkspace, map[string]string{
		"TOKEN": "secret://API_TOKEN",
	})
	require.Error(t, err)
	assert.Contains(t, err.Error(), "API_TOKEN")
}
