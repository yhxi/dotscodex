package main

import (
	"bufio"
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

func TestLimitsLoginRequiresExplicitAccountEvidence(t *testing.T) {
	for _, test := range []struct {
		result string
		want   bool
	}{
		{`{"account":null,"requiresOpenaiAuth":true}`, true},
		{`{"account":{"type":"apiKey"}}`, true},
		{`{"account":{"type":"chatgpt"}}`, false},
		{`{}`, false},
	} {
		var request strings.Builder
		response := bufio.NewScanner(strings.NewReader(`{"id":3,"result":` + test.result + "}" + "\n"))
		if got := limitsLoginRequired(json.NewEncoder(&request), response); got != test.want {
			t.Fatalf("account result %s: got %t, want %t", test.result, got, test.want)
		}
		if !strings.Contains(request.String(), `"refreshToken":false`) {
			t.Fatal("login diagnosis should only read account state")
		}
	}
}

func TestLimitsStatusCodes(t *testing.T) {
	for _, test := range []struct {
		failure error
		status  int
	}{
		{errLimitsLogin, http.StatusUnauthorized},
		{context.DeadlineExceeded, http.StatusGatewayTimeout},
		{errAppServerRequest, http.StatusBadGateway},
	} {
		response := httptest.NewRecorder()
		writeLimitsError(response, context.Background(), test.failure)
		if response.Code != test.status {
			t.Fatalf("error %v: got HTTP %d, want %d", test.failure, response.Code, test.status)
		}
	}
}
