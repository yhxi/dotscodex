package main

import (
	"context"
	"crypto/sha256"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func testRunnerJobs(t *testing.T) *runnerJobs {
	t.Helper()
	workspace, dir := t.TempDir(), t.TempDir()
	for _, args := range [][]string{{"init", "-q"}, {"-c", "user.name=Fixture", "-c", "user.email=fixture@example.test", "commit", "-qm", "initial", "--allow-empty"}} {
		if _, err := projectGit(context.Background(), workspace, nil, args...); err != nil {
			t.Fatal(err)
		}
	}
	cli := filepath.Join(dir, "fake-codex")
	script := `#!/bin/sh
case " $* " in
    *' --sandbox read-only '*) ;;
    *) printf 'write\n' >> changed.txt;;
esac
printf '%s\n' '{"type":"item.completed","item":{"type":"agent_message","text":"done"}}'
`
	if err := os.WriteFile(cli, []byte(script), 0700); err != nil {
		t.Fatal(err)
	}
	return &runnerJobs{dir: dir, executable: cli, workspace: workspace, timeout: 10 * time.Second, slots: make(chan struct{}, 1)}
}

func TestDurableJobReplay(t *testing.T) {
	jobs := testRunnerJobs(t)
	mux := http.NewServeMux()
	mux.HandleFunc("POST /jobs/{id}", jobs.handle)
	id := "msg_" + strings.Repeat("a", 64)
	request := func(body string) (int, jobReceipt) {
		w := httptest.NewRecorder()
		mux.ServeHTTP(w, httptest.NewRequest(http.MethodPost, "/jobs/"+id, strings.NewReader(body)))
		var receipt jobReceipt
		_ = json.Unmarshal(w.Body.Bytes(), &receipt)
		return w.Code, receipt
	}
	body := `{"prompt":"write"}`
	if status, receipt := request(body); status != 200 || receipt.Outcome != "running" {
		t.Fatalf("initial response: %d %+v", status, receipt)
	}
	if status, _ := request(`{"prompt":"different"}`); status != http.StatusConflict {
		t.Fatalf("changed input should conflict, got %d", status)
	}
	deadline := time.Now().Add(5 * time.Second)
	for {
		_, receipt := request(body)
		if receipt.Outcome == "finished" {
			break
		}
		if time.Now().After(deadline) {
			t.Fatalf("job failed to finish: %+v", receipt)
		}
		time.Sleep(10 * time.Millisecond)
	}
	reloaded := &runnerJobs{dir: jobs.dir, workspace: jobs.workspace, slots: make(chan struct{}, 1)}
	requestAfterRestart := httptest.NewRequest(http.MethodPost, "/jobs/"+id, strings.NewReader(body))
	requestAfterRestart.SetPathValue("id", id)
	response := httptest.NewRecorder()
	reloaded.handle(response, requestAfterRestart)
	if response.Code != 200 || !strings.Contains(response.Body.String(), `"outcome":"finished"`) {
		t.Fatalf("lost durable receipt: %s", response.Body.String())
	}
	content, err := os.ReadFile(filepath.Join(jobs.workspace, "changed.txt"))
	if err != nil || string(content) != "write\n" {
		t.Fatalf("task wrote more than once or not at all: %q, %v", content, err)
	}
}

func TestLegacyMobileJSONContract(t *testing.T) {
	jobs := testRunnerJobs(t)
	server := httptest.NewServer(runnerHandler(jobs.workspace, jobs.executable, jobs.dir, jobs.timeout))
	defer server.Close()
	response, err := server.Client().Post(server.URL+"/codex", "application/json", strings.NewReader(`{"prompt":"write"}`))
	if err != nil {
		t.Fatal(err)
	}
	defer response.Body.Close()
	var payload map[string]string
	if err := json.NewDecoder(response.Body).Decode(&payload); err != nil || response.StatusCode != 200 || !strings.HasPrefix(payload["reply"], "done") {
		t.Fatalf("unexpected legacy response: %d %+v %v", response.StatusCode, payload, err)
	}
}

func TestRunnerRestartDoesNotReplayUnknownWrites(t *testing.T) {
	jobs := testRunnerJobs(t)
	id := "msg_" + strings.Repeat("c", 64)
	input, err := json.Marshal(jobInput{Prompt: "write"})
	if err != nil {
		t.Fatal(err)
	}
	receipt := jobReceipt{Digest: fmt.Sprintf("%x", sha256.Sum256(input)), Outcome: "running"}
	if err := saveJobRecord(filepath.Join(jobs.dir, id+".json"), receipt); err != nil {
		t.Fatal(err)
	}
	request := httptest.NewRequest(http.MethodPost, "/jobs/"+id, strings.NewReader(string(input)))
	request.SetPathValue("id", id)
	response := httptest.NewRecorder()
	jobs.handle(response, request)
	if response.Code != 200 || !strings.Contains(response.Body.String(), `"outcome":"interrupted"`) {
		t.Fatalf("unexpected recovery response: %s", response.Body.String())
	}
	if _, err := os.Stat(filepath.Join(jobs.workspace, "changed.txt")); !os.IsNotExist(err) {
		t.Fatalf("interrupted job replayed: %v", err)
	}
}

func TestPreviewRequiresCleanBaseAndExplicitApply(t *testing.T) {
	jobs := testRunnerJobs(t)
	ctx := context.Background()
	id := "msg_" + strings.Repeat("b", 64)
	path := filepath.Join(jobs.workspace, "changed.txt")
	if _, err := jobs.run(ctx, id, "只读 inspect"); err != nil {
		t.Fatal(err)
	}
	if _, err := os.Stat(path); !os.IsNotExist(err) {
		t.Fatalf("read-only invocation wrote file: %v", err)
	}
	reply, err := jobs.run(ctx, id, "预览 edit")
	if err != nil || !strings.Contains(reply, "+write") {
		t.Fatalf("preview failed: %s %v", reply, err)
	}
	if _, err := os.Stat(path); !os.IsNotExist(err) {
		t.Fatalf("preview wrote to main project: %v", err)
	}
	if err := os.WriteFile(path, []byte("other work"), 0600); err != nil {
		t.Fatal(err)
	}
	if _, err := jobs.applyPreview(ctx, strings.Repeat("b", 10)); err == nil {
		t.Fatal("apply accepted a dirty project")
	}
	if err := os.Remove(path); err != nil {
		t.Fatal(err)
	}
	if _, err := jobs.applyPreview(ctx, strings.Repeat("b", 10)); err != nil {
		t.Fatal(err)
	}
	if content, err := os.ReadFile(path); err != nil || string(content) != "write\n" {
		t.Fatalf("patch was not applied: %q, %v", content, err)
	}
}
