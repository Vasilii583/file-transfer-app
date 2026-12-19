package main

import (
	"context"
	"net"
	"net/http"
	"testing"
	"time"
)

func TestLifecycleTracker(t *testing.T) {
	t0 := time.Date(2026, 12, 19, 10, 0, 0, 0, time.UTC)
	lc := newLifecycleTracker(t0, 60*time.Second, 15*time.Second, 2500*time.Millisecond)

	// 1. Stays alive during startup grace even without any client connection
	if done, _ := lc.shouldShutdown(t0.Add(30 * time.Second)); done {
		t.Fatalf("expected server to stay alive during startup grace")
	}
	if done, reason := lc.shouldShutdown(t0.Add(61 * time.Second)); !done || reason != "startup_grace_expired" {
		t.Fatalf("expected startup_grace_expired after 61s, got done=%v reason=%q", done, reason)
	}

	// 2. Stays alive across heartbeats
	lc = newLifecycleTracker(t0, 60*time.Second, 15*time.Second, 2500*time.Millisecond)
	lc.recordActivity(t0.Add(2 * time.Second))
	for i := 1; i <= 10; i++ {
		now := t0.Add(time.Duration(2+i*2) * time.Second)
		lc.recordActivity(now)
		if done, _ := lc.shouldShutdown(now.Add(1 * time.Second)); done {
			t.Fatalf("expected server to stay alive during heartbeats at step %d", i)
		}
	}

	// 3. Survives /_close followed by reload (GET / + /_ping) within closeGrace
	tClose := t0.Add(30 * time.Second)
	lc.recordClose(tClose)
	if done, _ := lc.shouldShutdown(tClose.Add(500 * time.Millisecond)); done {
		t.Fatalf("expected server to stay alive during closeGrace")
	}
	lc.recordActivity(tClose.Add(600 * time.Millisecond))
	if done, _ := lc.shouldShutdown(tClose.Add(5 * time.Second)); done {
		t.Fatalf("expected reload activity to cancel /_close shutdown")
	}

	// 4. Exits cleanly after /_close with no subsequent reload
	tClose2 := t0.Add(40 * time.Second)
	lc.recordClose(tClose2)
	if done, reason := lc.shouldShutdown(tClose2.Add(3 * time.Second)); !done || reason != "client_closed" {
		t.Fatalf("expected client_closed after closeGrace, got done=%v reason=%q", done, reason)
	}

	// 5. Exits cleanly when heartbeats stop past heartbeatTimeout
	lc = newLifecycleTracker(t0, 60*time.Second, 15*time.Second, 2500*time.Millisecond)
	lc.recordActivity(t0.Add(1 * time.Second))
	if done, _ := lc.shouldShutdown(t0.Add(10 * time.Second)); done {
		t.Fatalf("expected server to stay alive before heartbeatTimeout")
	}
	if done, reason := lc.shouldShutdown(t0.Add(17 * time.Second)); !done || reason != "heartbeat_timeout" {
		t.Fatalf("expected heartbeat_timeout, got done=%v reason=%q", done, reason)
	}

	// 6. Active upload/download prevents shutdown even if heartbeat/close fires
	lc = newLifecycleTracker(t0, 60*time.Second, 15*time.Second, 2500*time.Millisecond)
	lc.beginOp(t0.Add(1 * time.Second))
	if done, _ := lc.shouldShutdown(t0.Add(120 * time.Second)); done {
		t.Fatalf("expected active operation to prevent shutdown")
	}
	lc.endOp(t0.Add(120 * time.Second))
	if done, _ := lc.shouldShutdown(t0.Add(125 * time.Second)); done {
		t.Fatalf("expected server to stay alive right after operation ends")
	}
}

func TestHTTPServerLifecycleIntegration(t *testing.T) {
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatalf("listen failed: %v", err)
	}
	url := "http://" + ln.Addr().String()
	lc := newLifecycleTracker(time.Now(), 2*time.Second, 800*time.Millisecond, 300*time.Millisecond)
	srv := &http.Server{Handler: newAppMux(lc)}
	go func() {
		_ = srv.Serve(ln)
	}()
	defer srv.Shutdown(context.Background())

	if !waitUntilReady(url+"/_ready", 2*time.Second) {
		t.Fatalf("server did not become ready")
	}

	// /_ready should not mark client as connected
	lc.mu.Lock()
	connected := lc.everConnected
	lc.mu.Unlock()
	if connected {
		t.Fatalf("/_ready should not set everConnected=true")
	}

	// GET / + POST /_ping keeps server alive
	resp, err := http.Get(url + "/")
	if err != nil || resp.StatusCode != 200 {
		t.Fatalf("GET / failed: err=%v resp=%v", err, resp)
	}
	resp.Body.Close()

	resp, err = http.Post(url+"/_ping", "", nil)
	if err != nil || resp.StatusCode != 200 {
		t.Fatalf("POST /_ping failed: err=%v resp=%v", err, resp)
	}
	resp.Body.Close()

	// Simulate F5 reload: /_close followed quickly by GET / and /_ping
	resp, err = http.Post(url+"/_close", "", nil)
	if err != nil || resp.StatusCode != 200 {
		t.Fatalf("POST /_close failed: err=%v resp=%v", err, resp)
	}
	resp.Body.Close()

	time.Sleep(100 * time.Millisecond)
	resp, err = http.Get(url + "/")
	if err != nil || resp.StatusCode != 200 {
		t.Fatalf("reload GET / failed: err=%v resp=%v", err, resp)
	}
	resp.Body.Close()
	resp, err = http.Post(url+"/_ping", "", nil)
	if err != nil || resp.StatusCode != 200 {
		t.Fatalf("reload POST /_ping failed: err=%v resp=%v", err, resp)
	}
	resp.Body.Close()

	// Wait past closeGrace (300ms) while pinging once -> must still be alive
	time.Sleep(350 * time.Millisecond)
	if done, reason := lc.shouldShutdown(time.Now()); done {
		t.Fatalf("server should survive reload, got shutdown reason=%q", reason)
	}

	// Now real close with no reload -> should trigger shutdown after closeGrace
	resp, err = http.Post(url+"/_close", "", nil)
	if err != nil || resp.StatusCode != 200 {
		t.Fatalf("final POST /_close failed: err=%v resp=%v", err, resp)
	}
	resp.Body.Close()

	time.Sleep(350 * time.Millisecond)
	if done, reason := lc.shouldShutdown(time.Now()); !done || reason != "client_closed" {
		t.Fatalf("expected client_closed after real close, got done=%v reason=%q", done, reason)
	}
}
