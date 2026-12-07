package main

import (
	"context"
	"errors"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func TestProjectReportsPartialChanges(t *testing.T) {
	for _, tc := range []struct {
		name    string
		command string
		timeout time.Duration
	}{
		{name: "completed", command: `printf '%s\n' '{"type":"item.completed","item":{"type":"agent_message","text":"done"}}'`},
		{name: "failed", command: "exit 7"},
		{name: "timed out", command: "sleep 60", timeout: time.Second},
	} {
		t.Run(tc.name, func(t *testing.T) {
			workspace := t.TempDir()
			git := exec.Command("git", "init", "-q", workspace)
			if output, err := git.CombinedOutput(); err != nil {
				t.Fatalf("git init: %v: %s", err, output)
			}
			cli := filepath.Join(t.TempDir(), "fake-codex")
			script := "#!/bin/sh\nprintf 'saved\\n' > partial.txt\n" + tc.command + "\n"
			if err := os.WriteFile(cli, []byte(script), 0700); err != nil {
				t.Fatal(err)
			}
			ctx := context.Background()
			if tc.timeout != 0 {
				var cancel context.CancelFunc
				ctx, cancel = context.WithTimeout(ctx, tc.timeout)
				defer cancel()
			}
			reply, err := runCodexProject(ctx, cli, workspace, "edit a file")
			switch tc.name {
			case "completed":
				if err != nil || !strings.HasPrefix(reply, "done\n") {
					t.Fatalf("expected completed reply, got %q, %v", reply, err)
				}
			case "failed":
				var exitErr *exec.ExitError
				if !errors.As(err, &exitErr) || exitErr.ExitCode() != 7 {
					t.Fatalf("expected exit 7, got %v", err)
				}
			case "timed out":
				if !errors.Is(err, context.DeadlineExceeded) {
					t.Fatalf("expected timeout, got %v", err)
				}
			}
			if !strings.Contains(reply, "新增 partial.txt") {
				t.Fatalf("missing changed file: %q", reply)
			}
		})
	}
}
