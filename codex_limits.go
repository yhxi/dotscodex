package main

import (
	"bufio"
	"context"
	"encoding/json"
	"errors"
	"io"
	"os/exec"
	"strconv"
	"syscall"
)

type limitWindow struct {
	UsedPercent        *float64 `json:"usedPercent"`
	WindowDurationMins *int64   `json:"windowDurationMins"`
	ResetsAt           *int64   `json:"resetsAt"`
}

type limitSnapshot struct {
	Primary   *limitWindow `json:"primary"`
	Secondary *limitWindow `json:"secondary"`
}

func readCodexLimits(ctx context.Context, executable, workspace string) (limitSnapshot, error) {
	var snapshot limitSnapshot
	cmd := exec.CommandContext(ctx, executable, "app-server", "--listen", "stdio://")
	cmd.Dir = workspace
	cmd.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}
	cmd.Cancel = func() error {
		return syscall.Kill(-cmd.Process.Pid, syscall.SIGKILL)
	}
	stdin, err := cmd.StdinPipe()
	if err != nil {
		return snapshot, err
	}
	stdout, err := cmd.StdoutPipe()
	if err != nil {
		stdin.Close()
		return snapshot, err
	}
	if err := cmd.Start(); err != nil {
		stdin.Close()
		stdout.Close()
		return snapshot, err
	}
	defer func() {
		stdin.Close()
		cmd.Cancel()
		cmd.Wait()
	}()
	writer := json.NewEncoder(stdin)
	scanner := bufio.NewScanner(stdout)
	scanner.Buffer(make([]byte, 4096), 512*1024)
	if err := writer.Encode(map[string]any{
		"id": 1, "method": "initialize", "params": map[string]any{
			"clientInfo": map[string]string{"name": "dotsandcodex", "version": "1.0.0"},
		},
	}); err != nil {
		return snapshot, err
	}
	if err := readAppServerResult(scanner, 1, nil); err != nil {
		return snapshot, err
	}
	if err := writer.Encode(map[string]string{"method": "initialized"}); err != nil {
		return snapshot, err
	}
	if err := writer.Encode(map[string]any{"id": 2, "method": "account/rateLimits/read"}); err != nil {
		return snapshot, err
	}
	var response struct {
		RateLimits          limitSnapshot            `json:"rateLimits"`
		RateLimitsByLimitID map[string]limitSnapshot `json:"rateLimitsByLimitId"`
	}
	if err := readAppServerResult(scanner, 2, &response); err != nil {
		return snapshot, err
	}
	if codex, ok := response.RateLimitsByLimitID["codex"]; ok {
		return codex, nil
	}
	return response.RateLimits, nil
}

func readAppServerResult(scanner *bufio.Scanner, id int, result any) error {
	for scanner.Scan() {
		var message struct {
			ID     json.RawMessage `json:"id"`
			Result json.RawMessage `json:"result"`
			Error  json.RawMessage `json:"error"`
		}
		if err := json.Unmarshal(scanner.Bytes(), &message); err != nil {
			return err
		}
		if string(message.ID) != strconv.Itoa(id) {
			continue
		}
		if len(message.Error) != 0 || len(message.Result) == 0 {
			return errors.New("Codex app-server request failed")
		}
		if result != nil {
			return json.Unmarshal(message.Result, result)
		}
		return nil
	}
	if err := scanner.Err(); err != nil {
		return err
	}
	return io.ErrUnexpectedEOF
}
