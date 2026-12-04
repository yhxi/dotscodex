// Build inside the pinned WeClaw module; use only its Codex CLI agent.
package main

import (
	"context"
	"encoding/json"
	"flag"
	"log"
	"net"
	"net/http"
	"os"
	"strconv"
	"strings"
	"time"
	"unicode/utf8"

	"weclaw/agent"
)

func main() {
	workspace := flag.String("workspace", "", "absolute path to the local project")
	codex := flag.String("codex", "/usr/local/bin/codex", "absolute path to Codex CLI")
	flag.Parse()
	if info, err := os.Stat(*workspace); err != nil || !info.IsDir() {
		log.Fatal("a project directory is required")
	}
	if os.Getenv("LISTEN_PID") != strconv.Itoa(os.Getpid()) || os.Getenv("LISTEN_FDS") != "1" {
		log.Fatal("start this program using the systemd socket unit")
	}
	socket := os.NewFile(3, "dotsandcodex.socket")
	listener, err := net.FileListener(socket)
	socket.Close()
	if err != nil {
		log.Fatal(err)
	}
	defer listener.Close()
	worker := agent.NewCLIAgent(agent.CLIAgentConfig{
		Name:    "codex",
		Command: *codex,
		Cwd:     *workspace,
		Args:    []string{"--sandbox", "read-only", "-c", "approval_policy=never"},
	})
	slots := make(chan struct{}, 1)
	mux := http.NewServeMux()
	mux.HandleFunc("POST /codex", func(w http.ResponseWriter, r *http.Request) {
		var body struct {
			Prompt string `json:"prompt"`
		}
		reader := http.MaxBytesReader(w, r.Body, 1<<20)
		if err := json.NewDecoder(reader).Decode(&body); err != nil || strings.TrimSpace(body.Prompt) == "" {
			http.Error(w, "invalid request", http.StatusBadRequest)
			return
		}
		select {
		case slots <- struct{}{}:
			defer func() { <-slots }()
		default:
			http.Error(w, "busy", http.StatusTooManyRequests)
			return
		}
		ctx, cancel := context.WithTimeout(r.Context(), 3*time.Minute)
		defer cancel()
		// Use a fixed prefix so message text cannot become a CLI option.
		reply, err := worker.Chat(ctx, "wechat", "WeChat request:\n"+body.Prompt)
		if err != nil {
			log.Print("Codex request failed; verify CLI login and sandbox")
			http.Error(w, "codex failed", http.StatusBadGateway)
			return
		}
		if len(reply) > 28000 {
			reply = reply[:28000]
			for !utf8.ValidString(reply) {
				reply = reply[:len(reply)-1]
			}
			reply += "\n[回复过长，已截断]"
		}
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(map[string]string{"reply": reply})
	})
	server := http.Server{
		Handler: mux, ReadTimeout: 10 * time.Second, WriteTimeout: 185 * time.Second,
	}
	log.Fatal(server.Serve(listener))
}
