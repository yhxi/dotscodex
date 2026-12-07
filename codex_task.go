package main

import (
	"bufio"
	"context"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"sort"
	"strings"
	"syscall"
	"time"
	"unicode/utf8"
)

const maxAuditedFiles = 2500

var verificationCommand = regexp.MustCompile(`(?i)^\s*(?:python[0-9.]*\s+-m\s+)?(pytest|unittest|jest|vitest|eslint|ruff|mypy|tsc|shellcheck|pylint|py_compile|go (?:test|vet|build)|cargo (?:test|check|clippy|build)|(?:npm|pnpm|yarn) (?:run )?(?:test|lint|build|check)|git diff(?: --cached)? --check|node --check|dotnet (?:test|build)|make (?:test|check|lint))\b`)

type fileStamp struct {
	metadata string
	digest   string
}

type fileSnapshot struct {
	files    map[string]fileStamp
	complete bool
}

func snapshotProject(ctx context.Context, workspace string) fileSnapshot {
	result := fileSnapshot{files: make(map[string]fileStamp)}
	git := exec.CommandContext(ctx, "git", "ls-files", "-z", "--cached", "--others", "--exclude-standard")
	git.Dir = workspace
	data, err := git.Output()
	if err != nil {
		return result
	}
	root, err := os.OpenRoot(workspace)
	if err != nil {
		return result
	}
	defer root.Close()
	result.complete = true
	var bytesLeft int64 = 32 << 20
	for _, name := range strings.Split(string(data), "\x00") {
		if ctx.Err() != nil {
			result.complete = false
			break
		}
		if name == "" || !filepath.IsLocal(name) {
			continue
		}
		if _, exists := result.files[name]; exists {
			continue
		}
		if len(result.files) >= maxAuditedFiles {
			result.complete = false
			break
		}
		info, err := root.Lstat(name)
		if errors.Is(err, os.ErrNotExist) {
			continue
		}
		if err != nil {
			result.complete = false
			continue
		}
		stamp := fileStamp{metadata: fmt.Sprintf("%v:%d:%d", info.Mode(), info.Size(), info.ModTime().UnixNano())}
		if info.Mode()&os.ModeSymlink != 0 {
			if link, err := root.Readlink(name); err == nil {
				stamp.digest = "link:" + link
			}
		} else if info.Mode().IsRegular() && info.Size() <= 1<<20 && info.Size() <= bytesLeft {
			file, err := root.Open(name)
			if err == nil {
				hash := sha256.New()
				count, readErr := io.Copy(hash, io.LimitReader(file, 1<<20+1))
				file.Close()
				bytesLeft -= count
				if readErr == nil && count == info.Size() {
					stamp.digest = fmt.Sprintf("%v:%x", info.Mode(), hash.Sum(nil))
				}
			}
		}
		result.files[name] = stamp
	}
	return result
}

func workspaceChanges(before, after fileSnapshot) []string {
	var changes []string
	for name, stamp := range before.files {
		if next, exists := after.files[name]; !exists && after.complete {
			changes = append(changes, "删除 "+name)
		} else if exists && fileChanged(stamp, next) {
			changes = append(changes, "修改 "+name)
		}
	}
	if before.complete {
		for name := range after.files {
			if _, exists := before.files[name]; !exists {
				changes = append(changes, "新增 "+name)
			}
		}
	}
	sort.Strings(changes)
	return changes
}

func fileChanged(before, after fileStamp) bool {
	if before.digest != "" && after.digest != "" {
		return before.digest != after.digest
	}
	return before.metadata != after.metadata
}

func recordedCheck(command string, exitCode *int) string {
	if exitCode == nil {
		return ""
	}
	if shell := strings.Index(command, " -lc "); shell >= 0 {
		command = strings.Trim(command[shell+5:], "'\"")
	}
	match := verificationCommand.FindStringSubmatch(command)
	if match == nil {
		return ""
	}
	if strings.ContainsAny(command, ";&|\n") {
		return fmt.Sprintf("%s · 命令链退出码 %d", match[1], *exitCode)
	}
	if *exitCode == 0 {
		return match[1] + " · 通过"
	}
	return fmt.Sprintf("%s · 退出码 %d", match[1], *exitCode)
}

func runCodexProject(ctx context.Context, executable, workspace, prompt string) (string, error) {
	return runCodexProjectMode(ctx, executable, workspace, prompt, "workspace-write")
}

func runCodexProjectMode(ctx context.Context, executable, workspace, prompt, sandbox string) (string, error) {
	before := snapshotProject(ctx, workspace)
	command := exec.CommandContext(ctx, executable, "exec", "--json", "--model", codexModel,
		"--sandbox", sandbox, "-c", codexEffort, "-c", "approval_policy=never", "-")
	command.Dir = workspace
	command.Stdin = strings.NewReader("执行下面的微信任务。修改文件后，运行合适的验证，请如实汇报结果。\n\n" + prompt)
	command.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}
	command.Cancel = func() error { return syscall.Kill(-command.Process.Pid, syscall.SIGKILL) }
	stdout, err := command.StdoutPipe()
	if err != nil {
		return "", err
	}
	if err := command.Start(); err != nil {
		stdout.Close()
		return "", err
	}
	var reply string
	var checks []string
	scanner := bufio.NewScanner(stdout)
	scanner.Buffer(make([]byte, 4096), 8<<20)
	for scanner.Scan() {
		var event struct {
			Type string `json:"type"`
			Item struct {
				Type     string `json:"type"`
				Text     string `json:"text"`
				Command  string `json:"command"`
				ExitCode *int   `json:"exit_code"`
			} `json:"item"`
		}
		if json.Unmarshal(scanner.Bytes(), &event) != nil || event.Type != "item.completed" {
			continue
		}
		switch event.Item.Type {
		case "agent_message":
			reply = strings.TrimSpace(event.Item.Text)
		case "command_execution":
			if check := recordedCheck(event.Item.Command, event.Item.ExitCode); check != "" && len(checks) < 8 {
				checks = append(checks, check)
			}
		}
	}
	runErr := scanner.Err()
	if runErr != nil {
		_ = command.Cancel()
	}
	if err := command.Wait(); runErr == nil {
		runErr = err
	}
	if ctx.Err() != nil {
		runErr = ctx.Err()
	}
	if runErr == nil && reply == "" {
		runErr = errors.New("Codex returned no task reply")
	}
	// The execution deadline must still leave time to inspect any partial writes.
	auditContext, cancel := context.WithTimeout(context.WithoutCancel(ctx), 10*time.Second)
	defer cancel()
	after := snapshotProject(auditContext, workspace)
	changes := workspaceChanges(before, after)
	if runErr == nil && len(changes) == 0 && len(checks) == 0 && before.complete && after.complete {
		return reply, nil
	}
	lines := []string{"验收摘要"}
	if runErr == nil {
		lines = append([]string{truncateUTF8(reply, 23500), ""}, lines...)
	}
	if len(changes) > 0 {
		for i, change := range changes {
			if i == 12 {
				lines = append(lines, fmt.Sprintf("另有 %d 个文件变化。", len(changes)-i))
				break
			}
			lines = append(lines, "- "+truncateUTF8(strings.Join(strings.Fields(change), " "), 180))
		}
	}
	if runErr != nil && len(changes) == 0 && before.complete && after.complete {
		lines = append(lines, "此次核对未发现工作区文件变化。")
	}
	if !before.complete || !after.complete {
		lines = append(lines, "工作区文件核对未能完整覆盖。")
	}
	if len(checks) == 0 {
		lines = append(lines, "验证：未检测到常见测试、检查或构建命令。")
	} else {
		lines = append(lines, "验证："+strings.Join(checks, "；"))
	}
	return strings.Join(lines, "\n"), runErr
}

func truncateUTF8(text string, limit int) string {
	if len(text) <= limit {
		return text
	}
	text = text[:limit]
	for !utf8.ValidString(text) {
		text = text[:len(text)-1]
	}
	return text + "…"
}
