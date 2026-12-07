package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"strings"
	"time"
)

const maxPreviewPatch = 512 << 10

var previewCode = regexp.MustCompile(`^[a-f0-9]{10}$`)

type projectPreview struct {
	Base  string
	Patch []byte
	Used  bool
}

func projectGit(ctx context.Context, workspace string, input []byte, args ...string) ([]byte, error) {
	command := exec.CommandContext(ctx, "git", args...)
	command.Dir = workspace
	command.Stdin = bytes.NewReader(input)
	return command.Output()
}

func cleanProjectBase(ctx context.Context, workspace string) (string, error) {
	status, err := projectGit(ctx, workspace, nil, "status", "--porcelain", "--untracked-files=all")
	if err != nil || len(status) != 0 {
		return "", errors.New("project is not clean")
	}
	base, err := projectGit(ctx, workspace, nil, "rev-parse", "--verify", "HEAD")
	return strings.TrimSpace(string(base)), err
}

func (jobs *runnerJobs) run(ctx context.Context, id, prompt string) (string, error) {
	words := strings.Fields(prompt)
	if len(words) < 2 {
		return runCodexProject(ctx, jobs.executable, jobs.workspace, prompt)
	}
	text := strings.TrimSpace(strings.TrimPrefix(strings.TrimSpace(prompt), words[0]))
	switch words[0] {
	case "只读":
		return runCodexProjectMode(ctx, jobs.executable, jobs.workspace, text, "read-only")
	case "预览":
		return jobs.preview(ctx, id, text)
	case "应用":
		return jobs.applyPreview(ctx, strings.ToLower(text))
	default:
		return runCodexProject(ctx, jobs.executable, jobs.workspace, prompt)
	}
}

func (jobs *runnerJobs) preview(ctx context.Context, id, prompt string) (string, error) {
	base, err := cleanProjectBase(ctx, jobs.workspace)
	if err != nil {
		return "预览需要有提交记录且干净的主工作区。", err
	}
	parent, err := os.MkdirTemp(jobs.dir, ".preview-")
	if err != nil {
		return "无法建立预览目录。", err
	}
	defer os.Remove(parent)
	worktree := filepath.Join(parent, "worktree")
	if _, err = projectGit(ctx, jobs.workspace, nil, "worktree", "add", "--detach", worktree, base); err != nil {
		return "无法建立独立工作区。", err
	}
	defer func() {
		cleanup, cancel := context.WithTimeout(context.Background(), 10*time.Second)
		defer cancel()
		_, _ = projectGit(cleanup, jobs.workspace, nil, "worktree", "remove", "--force", worktree)
	}()
	reply, err := runCodexProject(ctx, jobs.executable, worktree, prompt)
	if err != nil {
		return "独立工作区中的预览未完成。\n" + reply, err
	}
	if _, err := projectGit(ctx, worktree, nil, "add", "-A", "--", "."); err != nil {
		return "无法收集预览变更。", err
	}
	patch, err := projectGit(ctx, worktree, nil, "diff", "--cached", "--binary", "--no-ext-diff", "--no-textconv", base, "--")
	if err != nil || len(patch) > maxPreviewPatch {
		return "无法保存差异，或差异超过 512 KiB。", errors.New("preview patch unavailable")
	}
	if len(patch) == 0 {
		return "预览完成，工作树没有文件变更。\n" + reply, nil
	}
	if err := saveJobRecord(filepath.Join(jobs.dir, id+".preview"), projectPreview{Base: base, Patch: patch}); err != nil {
		return "无法保存差异。", err
	}
	code := strings.TrimPrefix(id, "msg_")[:10]
	return fmt.Sprintf("预览编号：%s\n确认后发送 /codex 应用 %s\n\n%s\n\n差异节选\n%s", code, code,
		truncateUTF8(reply, 12000), truncateUTF8(string(patch), 10000)), nil
}

func (jobs *runnerJobs) applyPreview(ctx context.Context, code string) (string, error) {
	if !previewCode.MatchString(code) {
		return "用法：/codex 应用 预览编号", errors.New("invalid preview code")
	}
	matches, err := filepath.Glob(filepath.Join(jobs.dir, "msg_"+code+"*.preview"))
	if err != nil || len(matches) != 1 {
		return "找不到唯一的预览。", errors.New("unknown preview")
	}
	data, err := os.ReadFile(matches[0])
	var preview projectPreview
	if err != nil || json.Unmarshal(data, &preview) != nil || preview.Used {
		return "该预览已提交应用或无法读取。请核对工作区后再生成预览。", errors.New("preview unavailable")
	}
	base, err := cleanProjectBase(ctx, jobs.workspace)
	if err != nil || base != preview.Base {
		return "主工作区自预览后发生变化，请重新预览。", errors.New("preview base changed")
	}
	if _, err := projectGit(ctx, jobs.workspace, preview.Patch, "apply", "--index", "--check", "-"); err != nil {
		return "差异无法干净应用，请重新预览。", err
	}
	preview.Used = true
	if err := saveJobRecord(matches[0], preview); err != nil {
		return "无法保存应用状态。", err
	}
	if _, err := projectGit(ctx, jobs.workspace, preview.Patch, "apply", "--index", "-"); err != nil {
		return "应用中断，请核对主工作区。", err
	}
	return "差异已应用到主工作区并暂存，等待检视和提交。", nil
}
