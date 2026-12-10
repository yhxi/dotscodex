package main

import (
	"bufio"
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"os/exec"
	"strconv"
	"syscall"
)

var (
	errAppServerRequest = errors.New("Codex app-server request failed")
	errLimitsLogin      = errors.New("ChatGPT login required for limits")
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
		if errors.Is(err, errAppServerRequest) && limitsLoginRequired(writer, scanner) {
			return snapshot, errLimitsLogin
		}
		return snapshot, err
	}
	if codex, ok := response.RateLimitsByLimitID["codex"]; ok {
		return codex, nil
	}
	return response.RateLimits, nil
}

func limitsLoginRequired(writer *json.Encoder, scanner *bufio.Scanner) bool {
	// An upstream failure alone does not establish that the user is logged out.
	// Inspect account metadata only on failure so successful queries take one RPC.
	if err := writer.Encode(map[string]any{
		"id": 3, "method": "account/read", "params": map[string]bool{"refreshToken": false},
	}); err != nil {
		return false
	}
	var result struct {
		Account json.RawMessage `json:"account"`
	}
	if err := readAppServerResult(scanner, 3, &result); err != nil {
		return false
	}
	if string(result.Account) == "null" {
		return true
	}
	var account struct {
		Type string `json:"type"`
	}
	if err := json.Unmarshal(result.Account, &account); err != nil {
		return false
	}
	return account.Type == "apiKey" || account.Type == "amazonBedrock"
}

func writeLimitsError(w http.ResponseWriter, ctx context.Context, err error) {
	switch {
	case errors.Is(ctx.Err(), context.DeadlineExceeded), errors.Is(err, context.DeadlineExceeded):
		http.Error(w, "Codex limits timed out", http.StatusGatewayTimeout)
	case errors.Is(err, errLimitsLogin):
		http.Error(w, "ChatGPT login required", http.StatusUnauthorized)
	default:
		http.Error(w, "Codex limits unavailable", http.StatusBadGateway)
	}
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
		if len(message.Error) != 0 && string(message.Error) != "null" {
			return errAppServerRequest
		}
		if len(message.Result) == 0 || string(message.Result) == "null" {
			return io.ErrUnexpectedEOF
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
