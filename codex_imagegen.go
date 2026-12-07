package main

import (
	"bufio"
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"strings"
	"syscall"
)

const maxGeneratedImage = 20 << 20

var codexThreadID = regexp.MustCompile(`^[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}$`)

func generateCodexImage(ctx context.Context, executable, workspace, prompt string) ([]byte, error) {
	command := exec.CommandContext(ctx, executable, "exec", "--json", "--ephemeral", "--model", codexModel,
		"--sandbox", "read-only", "-c", codexEffort, "-c", "approval_policy=never",
		"--enable", "image_generation", "-",
	)
	command.Dir = workspace
	command.Stdin = strings.NewReader("请调用内置图像生成工具，按以下用户需求生成一张图。直接生成图片。\n\n需求：" + prompt)
	command.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}
	command.Cancel = func() error {
		return syscall.Kill(-command.Process.Pid, syscall.SIGKILL)
	}
	stdout, err := command.StdoutPipe()
	if err != nil {
		return nil, err
	}
	if err := command.Start(); err != nil {
		stdout.Close()
		return nil, err
	}
	scanner := bufio.NewScanner(stdout)
	scanner.Buffer(make([]byte, 4096), 1<<20)
	threadID := ""
	for scanner.Scan() {
		var event struct {
			Type     string `json:"type"`
			ThreadID string `json:"thread_id"`
		}
		if json.Unmarshal(scanner.Bytes(), &event) == nil && event.Type == "thread.started" {
			threadID = event.ThreadID
		}
	}
	if err := scanner.Err(); err != nil {
		command.Cancel()
		command.Wait()
		return nil, err
	}
	if err := command.Wait(); err != nil {
		return nil, err
	}
	if !codexThreadID.MatchString(threadID) {
		return nil, errors.New("no Codex image generation thread")
	}
	return readGeneratedPNG(threadID)
}

func readGeneratedPNG(threadID string) ([]byte, error) {
	home := os.Getenv("CODEX_HOME")
	if home == "" {
		userHome, err := os.UserHomeDir()
		if err != nil {
			return nil, err
		}
		home = filepath.Join(userHome, ".codex")
	}
	root, err := os.OpenRoot(filepath.Join(home, "generated_images"))
	if err != nil {
		return nil, err
	}
	defer root.Close()
	output, err := root.Open(threadID)
	if err != nil {
		return nil, err
	}
	defer output.Close()
	entries, err := output.ReadDir(-1)
	if err != nil {
		return nil, err
	}
	for _, entry := range entries {
		if !entry.Type().IsRegular() || !strings.EqualFold(filepath.Ext(entry.Name()), ".png") {
			continue
		}
		file, err := root.Open(filepath.Join(threadID, entry.Name()))
		if err != nil {
			return nil, err
		}
		data, err := io.ReadAll(io.LimitReader(file, maxGeneratedImage+1))
		file.Close()
		if err != nil {
			return nil, err
		}
		if len(data) <= maxGeneratedImage && http.DetectContentType(data) == "image/png" {
			return data, nil
		}
	}
	return nil, errors.New("no supported PNG from Codex image generation")
}
