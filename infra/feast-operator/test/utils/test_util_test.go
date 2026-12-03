package utils

import (
	"context"
	"io"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

const fakeKubectlScript = `#!/bin/sh
printf '%s\n' "$*" >> "$KUBECTL_LOG"
case "$*" in
"get featurestores.feast.dev simple-feast-remote-setup -n test-ns-remote-registry -o json")
	cat <<'JSON'
{"apiVersion":"feast.dev/v1","kind":"FeatureStore","metadata":{"name":"simple-feast-remote-setup","namespace":"test-ns-remote-registry","annotations":{"test-canary":"feature-store-canary"}},"spec":{"services":{"registry":{"remote":{"feastRef":{"name":"simple-feast-setup","namespace":"test-ns-feast"}}}}}}
JSON
	;;
"get featurestores.feast.dev simple-feast-remote-setup -n test-ns-remote-registry -o jsonpath={.status.conditions}")
	printf '%s\n' '[{"type":"Ready","status":"False"}]'
	;;
"get deployment feast-simple-feast-remote-setup -n test-ns-remote-registry -o jsonpath={.status}")
	printf '%s\n' '{"conditions":[]}'
	;;
"get pods -n test-ns-feast -l feast.dev/name=simple-feast-setup -o json")
	printf '%s\n' '{"apiVersion":"v1","kind":"PodList","items":[{"metadata":{"name":"registry-0","namespace":"test-ns-feast","labels":{"feast.dev/name":"simple-feast-setup"}},"spec":{"containers":[{"name":"registry","env":[{"name":"POSTGRES_PASSWORD","value":"super-secret-canary"}]}]},"status":{"initContainerStatuses":[{"name":"registry-init","restartCount":1}],"containerStatuses":[{"name":"registry","restartCount":1}]}}]}'
	;;
"get pods -n test-ns-remote-registry -l feast.dev/name=simple-feast-remote-setup -o json")
	printf '%s\n' '{"apiVersion":"v1","kind":"PodList","items":[]}'
	;;
"get pod registry-0 -n test-ns-feast -o jsonpath={.status}")
	printf '%s\n' '{"phase":"Running"}'
	;;
esac
`

const fakeGenericKubectlScript = `#!/bin/sh
printf '%s\n' "$*" >> "$KUBECTL_LOG"
case "$*" in
"get deployment feast-operator-controller-manager -n feast-operator-system -o jsonpath={.status}")
	printf '%s\n' '{"conditions":[]}'
	;;
"get deployment feast-operator-controller-manager -n feast-operator-system -o json")
	printf '%s\n' '{"apiVersion":"apps/v1","kind":"Deployment","metadata":{"name":"feast-operator-controller-manager","namespace":"feast-operator-system"},"spec":{"selector":{"matchLabels":{"control-plane":"controller-manager"}}},"status":{}}'
	;;
"get pods -n feast-operator-system -l control-plane=controller-manager -o json")
	printf '%s\n' '{"apiVersion":"v1","kind":"PodList","items":[{"metadata":{"name":"operator-0","namespace":"feast-operator-system","labels":{"control-plane":"controller-manager"}},"spec":{},"status":{}}]}'
	;;
"get pod operator-0 -n feast-operator-system -o jsonpath={.status}")
	printf '%s\n' '{"phase":"Running"}'
	;;
esac
`

const slowKubectlScript = `#!/bin/sh
printf '%s\n' "$*" >> "$KUBECTL_LOG"
case "$*" in
"slow")
	printf 'partial stdout\n'
	printf 'partial stderr\n' >&2
	exec sleep 5
	;;
esac
`

const slowPodListKubectlScript = `#!/bin/sh
printf '%s\n' "$*" >> "$KUBECTL_LOG"
case "$*" in
"get pods -n test-ns-feast -l feast.dev/name=simple-feast-setup -o wide")
	exit 0
	;;
"get pods -n test-ns-feast -l feast.dev/name=simple-feast-setup -o json")
	exec sleep 5
	;;
esac
`

const failingPodListKubectlScript = `#!/bin/sh
printf '%s\n' "$*" >> "$KUBECTL_LOG"
case "$*" in
"get pods -n test-ns-feast -l feast.dev/name=simple-feast-setup -o wide")
	exit 0
	;;
"get pods -n test-ns-feast -l feast.dev/name=simple-feast-setup -o json")
	printf 'pod/not-a-pod\n' >&2
	exit 1
	;;
"get pod not-a-pod -n test-ns-feast -o jsonpath={.status}")
	printf 'UNEXPECTED\n'
	;;
esac
`

func TestDumpFeatureStoreDeploymentDiagnosticsIncludesRemoteRegistryNamespace(t *testing.T) {
	logPath := installFakeKubectl(t, fakeKubectlScript)

	output := captureStdout(t, func() {
		dumpFeatureStoreDeploymentDiagnostics("test-ns-remote-registry", "simple-feast-remote-setup", "feast-simple-feast-remote-setup")
	})

	if !strings.Contains(output, "remote registry namespace test-ns-feast") {
		t.Fatalf("remote registry namespace was not dumped:\n%s", output)
	}
	for _, canary := range []string{"super-secret-canary", "feature-store-canary"} {
		if strings.Contains(output, canary) {
			t.Fatalf("a spec value %q was written to the diagnostics:\n%s", canary, output)
		}
	}
	if !strings.Contains(output, "get pods -n test-ns-feast -l feast.dev/name=simple-feast-setup -o json\n(output parsed but not printed)") {
		t.Fatalf("pod list was not parsed silently:\n%s", output)
	}

	invocations := readInvocations(t, logPath)
	for _, want := range []string{
		"get featurestores.feast.dev simple-feast-remote-setup -n test-ns-remote-registry -o jsonpath={.status.conditions}",
		"get deployment feast-simple-feast-remote-setup -n test-ns-remote-registry -o jsonpath={.status}",
		"logs -n feast-operator-system deploy/feast-operator-controller-manager --tail=200",
		"get pods -n test-ns-feast -l feast.dev/name=simple-feast-setup -o wide",
		"get pod registry-0 -n test-ns-feast -o jsonpath={.status}",
		"logs registry-0 -n test-ns-feast --all-containers --tail=100 --ignore-errors --prefix",
		"logs registry-0 -n test-ns-feast --container registry-init --tail=100 --ignore-errors --prefix --previous",
		"logs registry-0 -n test-ns-feast --container registry --tail=100 --ignore-errors --prefix --previous",
		"get networkpolicies -n test-ns-feast -o yaml",
		"get events -n test-ns-feast --sort-by=.lastTimestamp",
		"get pods -n test-ns-remote-registry -l feast.dev/name=simple-feast-remote-setup -o wide",
	} {
		if !strings.Contains(invocations, want+"\n") {
			t.Fatalf("missing kubectl invocation %q in:\n%s", want, invocations)
		}
	}

	for _, forbidden := range []string{
		"get featurestores.feast.dev simple-feast-remote-setup -n test-ns-remote-registry -o yaml",
		"get deployment feast-simple-feast-remote-setup -n test-ns-remote-registry -o yaml",
		"describe pod",
		"get pods -n test-ns-feast -o json",
		"get pods -n test-ns-remote-registry -o json",
	} {
		if strings.Contains(invocations, forbidden) {
			t.Fatalf("diagnostics used an unscoped or full object dump %q:\n%s", forbidden, invocations)
		}
	}

	operatorIndex := strings.Index(invocations, "logs -n feast-operator-system deploy/feast-operator-controller-manager --tail=200")
	remoteIndex := strings.Index(invocations, "get pods -n test-ns-feast -l feast.dev/name=simple-feast-setup -o wide")
	baseIndex := strings.Index(invocations, "get pods -n test-ns-remote-registry -l feast.dev/name=simple-feast-remote-setup -o wide")
	if operatorIndex < 0 || remoteIndex < 0 || baseIndex < 0 {
		t.Fatalf("missing ordered diagnostic invocations:\n%s", invocations)
	}
	if !(operatorIndex < remoteIndex && remoteIndex < baseIndex) {
		t.Fatalf("operator and remote diagnostics were not prioritized:\n%s", invocations)
	}
}

func TestDumpDeploymentDiagnosticsScopesPodsToDeployment(t *testing.T) {
	logPath := installFakeKubectl(t, fakeGenericKubectlScript)

	_ = captureStdout(t, func() {
		DumpDeploymentDiagnostics(FeastControllerNamespace, ControllerDeploymentName)
	})

	invocations := readInvocations(t, logPath)
	for _, want := range []string{
		"get deployment feast-operator-controller-manager -n feast-operator-system -o jsonpath={.status}",
		"logs -n feast-operator-system deploy/feast-operator-controller-manager --tail=200",
		"get pods -n feast-operator-system -l control-plane=controller-manager -o wide",
		"get pods -n feast-operator-system -l control-plane=controller-manager -o json",
		"get pod operator-0 -n feast-operator-system -o jsonpath={.status}",
	} {
		if !strings.Contains(invocations, want+"\n") {
			t.Fatalf("missing kubectl invocation %q in:\n%s", want, invocations)
		}
	}
	if strings.Contains(invocations, "get pods -n feast-operator-system -o json") {
		t.Fatalf("generic diagnostics listed every pod in the namespace:\n%s", invocations)
	}
}

func TestKubectlWithDeadlineTimesOutWithPartialOutput(t *testing.T) {
	installFakeKubectl(t, slowKubectlScript)

	start := time.Now()
	stdout, stderr, err := kubectlWithDeadline(context.Background(), 500*time.Millisecond, "slow")
	if err == nil || !strings.Contains(err.Error(), "timed out after 500ms") {
		t.Fatalf("expected a per-command timeout error, got %v", err)
	}
	if !strings.Contains(string(stdout), "partial stdout") {
		t.Fatalf("partial stdout was not preserved: %q", stdout)
	}
	if !strings.Contains(string(stderr), "partial stderr") {
		t.Fatalf("partial stderr was not preserved: %q", stderr)
	}
	if elapsed := time.Since(start); elapsed > 3*time.Second {
		t.Fatalf("timed-out command returned too slowly: %s", elapsed)
	}
}

func TestKubectlWithDeadlineHonorsParentBudget(t *testing.T) {
	installFakeKubectl(t, slowKubectlScript)

	ctx, cancel := context.WithTimeout(context.Background(), 500*time.Millisecond)
	defer cancel()

	_, _, err := kubectlWithDeadline(ctx, 5*time.Second, "slow")
	if err == nil || !strings.Contains(err.Error(), "diagnostic budget exhausted") {
		t.Fatalf("expected the parent budget to win, got %v", err)
	}
}

func TestDumpNamespaceDiagnosticsStopsWhenBudgetExpires(t *testing.T) {
	installFakeKubectl(t, slowPodListKubectlScript)

	ctx, cancel := context.WithTimeout(context.Background(), 500*time.Millisecond)
	defer cancel()

	start := time.Now()
	output := captureStdout(t, func() {
		dumpNamespaceDiagnostics(ctx, "test-ns-feast", "feast.dev/name=simple-feast-setup")
	})
	if elapsed := time.Since(start); elapsed > 3*time.Second {
		t.Fatalf("diagnostics outlived the shared budget: %s", elapsed)
	}
	if !strings.Contains(output, "diagnostic budget exhausted") {
		t.Fatalf("budget exhaustion was not reported:\n%s", output)
	}
}

func TestDumpNamespaceDiagnosticsDoesNotParseStderrAsPods(t *testing.T) {
	logPath := installFakeKubectl(t, failingPodListKubectlScript)

	output := captureStdout(t, func() {
		dumpNamespaceDiagnostics(context.Background(), "test-ns-feast", "feast.dev/name=simple-feast-setup")
	})
	if !strings.Contains(output, "(skipping pod details because the pod list failed)") {
		t.Fatalf("failed pod list was not handled:\n%s", output)
	}
	invocations := readInvocations(t, logPath)
	if strings.Contains(invocations, "get pod not-a-pod") {
		t.Fatalf("stderr was parsed as pod names:\n%s", invocations)
	}
}

func installFakeKubectl(t *testing.T, script string) string {
	t.Helper()

	binDir := t.TempDir()
	scriptPath := filepath.Join(binDir, "kubectl")
	if err := os.WriteFile(scriptPath, []byte(script), 0o755); err != nil {
		t.Fatalf("write fake kubectl: %v", err)
	}

	logPath := filepath.Join(t.TempDir(), "kubectl.log")
	t.Setenv("PATH", binDir+string(os.PathListSeparator)+os.Getenv("PATH"))
	t.Setenv("KUBECTL_LOG", logPath)
	return logPath
}

func readInvocations(t *testing.T, logPath string) string {
	t.Helper()

	invocations, err := os.ReadFile(logPath)
	if err != nil {
		t.Fatalf("read fake kubectl log: %v", err)
	}
	return string(invocations)
}

func captureStdout(t *testing.T, fn func()) string {
	t.Helper()

	original := os.Stdout
	reader, writer, err := os.Pipe()
	if err != nil {
		t.Fatalf("create stdout pipe: %v", err)
	}
	os.Stdout = writer
	defer func() {
		os.Stdout = original
	}()

	fn()

	if err := writer.Close(); err != nil {
		t.Fatalf("close stdout pipe: %v", err)
	}
	out, err := io.ReadAll(reader)
	if err != nil {
		t.Fatalf("read stdout pipe: %v", err)
	}
	return string(out)
}
