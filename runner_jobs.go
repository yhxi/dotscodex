package main

import (
	"context"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"sync"
	"time"
)

var runnerJobID = regexp.MustCompile(`^msg_[0-9a-f]{64}$`)

type jobInput struct {
	Prompt    string  `json:"prompt"`
	ExpiresAt float64 `json:"expires_at"`
}

type jobReceipt struct {
	Digest  string `json:"digest"`
	Outcome string `json:"outcome"`
	Reply   string `json:"reply,omitempty"`
}

type runnerJobs struct {
	dir, executable, workspace string
	timeout                    time.Duration
	slots                      chan struct{}
	mu                         sync.Mutex
	active                     string
}

func saveJobRecord(path string, value any) error {
	file, err := os.CreateTemp(filepath.Dir(path), ".pending-")
	if err != nil {
		return err
	}
	defer os.Remove(file.Name())
	if err = json.NewEncoder(file).Encode(value); err == nil {
		err = file.Sync()
	}
	if closeErr := file.Close(); err == nil {
		err = closeErr
	}
	if err != nil {
		return err
	}
	if err = os.Rename(file.Name(), path); err != nil {
		return err
	}
	dir, err := os.Open(filepath.Dir(path))
	if err != nil {
		return err
	}
	defer dir.Close()
	return dir.Sync()
}

func (jobs *runnerJobs) handle(w http.ResponseWriter, r *http.Request) {
	id := r.PathValue("id")
	var input jobInput
	if !runnerJobID.MatchString(id) || json.NewDecoder(http.MaxBytesReader(w, r.Body, 1<<20)).Decode(&input) != nil || strings.TrimSpace(input.Prompt) == "" {
		http.Error(w, "invalid job", http.StatusBadRequest)
		return
	}
	payload, _ := json.Marshal(input)
	digest := fmt.Sprintf("%x", sha256.Sum256(payload))
	path := filepath.Join(jobs.dir, id+".json")
	jobs.mu.Lock()
	defer jobs.mu.Unlock()
	receipt := jobReceipt{Digest: digest, Outcome: "running"}
	data, err := os.ReadFile(path)
	switch {
	case err == nil:
		if json.Unmarshal(data, &receipt) != nil {
			http.Error(w, "invalid stored job", http.StatusInternalServerError)
			return
		}
		if receipt.Digest != digest {
			http.Error(w, "job content changed", http.StatusConflict)
			return
		}
		if receipt.Outcome == "running" && jobs.active != id {
			receipt.Outcome = "interrupted"
			receipt.Reply = "执行服务重启或未能保存结果。若任务可能写入文件，请核对工作区。"
			err = saveJobRecord(path, receipt)
		}
	case errors.Is(err, os.ErrNotExist):
		if jobExpired(input.ExpiresAt) {
			receipt.Outcome = "expired"
			receipt.Reply = "超过预约截止时间，已跳过。"
			err = saveJobRecord(path, receipt)
			break
		}
		select {
		case jobs.slots <- struct{}{}:
		default:
			http.Error(w, "busy", http.StatusTooManyRequests)
			return
		}
		err = saveJobRecord(path, receipt)
		if err == nil {
			jobs.active = id
			go jobs.execute(id, path, input, receipt)
		} else {
			<-jobs.slots
		}
	}
	if err != nil {
		http.Error(w, "job storage unavailable", http.StatusServiceUnavailable)
		return
	}
	w.Header().Set("Content-Type", "application/json")
	_ = json.NewEncoder(w).Encode(receipt)
}

func jobExpired(deadline float64) bool {
	return deadline > 0 && float64(time.Now().UnixNano())/1e9 > deadline
}

func (jobs *runnerJobs) execute(id, path string, input jobInput, receipt jobReceipt) {
	ctx, cancel := context.WithTimeout(context.Background(), jobs.timeout)
	defer cancel()
	if jobExpired(input.ExpiresAt) {
		receipt.Outcome, receipt.Reply = "expired", "超过预约截止时间，已跳过。"
	} else {
		reply, err := jobs.run(ctx, id, input.Prompt)
		receipt.Outcome = "finished"
		if errors.Is(err, context.DeadlineExceeded) || errors.Is(ctx.Err(), context.DeadlineExceeded) {
			receipt.Outcome = "timed_out"
		} else if err != nil {
			receipt.Outcome = "failed"
		}
		receipt.Reply = truncateUTF8(reply, maxReply)
	}
	jobs.mu.Lock()
	defer jobs.mu.Unlock()
	if err := saveJobRecord(path, receipt); err != nil {
		fmt.Fprintln(os.Stderr, "could not save final runner job receipt")
	}
	jobs.active = ""
	<-jobs.slots
}
