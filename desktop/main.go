package main

import (
	"context"
	_ "embed"
	"encoding/json"
	"fmt"
	"io"
	"mime/multipart"
	"net"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"runtime"
	"strconv"
	"strings"
	"sync"
	"time"
)

//go:embed ui.html
var uiHTML []byte

const (
	defaultServerURL = "https://file-transfer-api-c0aj.onrender.com"
	maxFileSize      = 50 * 1024 * 1024
	maxRetries       = 4
	requestTimeout   = 120 * time.Second
)

type progressState struct {
	mu        sync.RWMutex
	Phase     string  `json:"phase"`
	Percent   float64 `json:"percent"`
	Sent      int64   `json:"sent"`
	Total     int64   `json:"total"`
	Message   string  `json:"message"`
	Filename  string  `json:"filename,omitempty"`
	SavedPath string  `json:"saved_path,omitempty"`
}

func (p *progressState) set(phase string, pct float64, sent, total int64, msg string) {
	p.mu.Lock()
	defer p.mu.Unlock()
	p.Phase = phase
	p.Percent = pct
	p.Sent = sent
	p.Total = total
	p.Message = msg
}

func (p *progressState) snapshot() map[string]any {
	p.mu.RLock()
	defer p.mu.RUnlock()
	return map[string]any{
		"phase":      p.Phase,
		"percent":    p.Percent,
		"sent":       p.Sent,
		"total":      p.Total,
		"message":    p.Message,
		"filename":   p.Filename,
		"saved_path": p.SavedPath,
	}
}

type countingReader struct {
	r       io.Reader
	total   int64
	read    int64
	onChunk func(read, total int64)
}

func (c *countingReader) Read(p []byte) (int, error) {
	n, err := c.r.Read(p)
	if n > 0 {
		c.read += int64(n)
		if c.onChunk != nil {
			c.onChunk(c.read, c.total)
		}
	}
	return n, err
}

var (
	uploadProg   = &progressState{Phase: "idle"}
	downloadProg = &progressState{Phase: "idle"}
	codeCleanRe  = regexp.MustCompile("[^0-9A-Za-z]")
)

func getServerURL() string {
	if v := strings.TrimSpace(os.Getenv("FILE_TRANSFER_SERVER_URL")); v != "" {
		return strings.TrimRight(v, "/")
	}
	return defaultServerURL
}

func getDownloadsDir() string {
	home, err := os.UserHomeDir()
	if err != nil {
		return "."
	}
	dl := filepath.Join(home, "Downloads")
	if st, err := os.Stat(dl); err == nil && st.IsDir() {
		return dl
	}
	return home
}

func uniqueDestPath(dir, filename string) string {
	safe := filepath.Base(strings.TrimSpace(filename))
	if safe == "" || safe == "." || safe == ".." {
		safe = "downloaded_file"
	}
	// Strip Windows-illegal filename characters
	safe = strings.Map(func(r rune) rune {
		if r < 32 || strings.ContainsRune("<>:\"/\\|?*", r) {
			return '_'
		}
		return r
	}, safe)
	candidate := filepath.Join(dir, safe)
	if _, err := os.Stat(candidate); os.IsNotExist(err) {
		return candidate
	}
	ext := filepath.Ext(safe)
	stem := strings.TrimSuffix(safe, ext)
	for i := 1; i < 1000; i++ {
		c := filepath.Join(dir, fmt.Sprintf("%s (%d)%s", stem, i, ext))
		if _, err := os.Stat(c); os.IsNotExist(err) {
			return c
		}
	}
	return filepath.Join(dir, fmt.Sprintf("%s_%d%s", stem, time.Now().Unix(), ext))
}

func writeJSON(w http.ResponseWriter, status int, v any) {
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(v)
}

func handleUpload(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodPost {
		writeJSON(w, http.StatusMethodNotAllowed, map[string]string{"detail": "Method not allowed"})
		return
	}

	r.Body = http.MaxBytesReader(w, r.Body, maxFileSize+2*1024*1024)
	if err := r.ParseMultipartForm(4 << 20); err != nil {
		writeJSON(w, http.StatusBadRequest, map[string]string{"detail": "Файл слишком большой (максимум 50 МБ) или повреждён запрос."})
		return
	}
	defer func() {
		if r.MultipartForm != nil {
			_ = r.MultipartForm.RemoveAll()
		}
	}()

	file, header, err := r.FormFile("file")
	if err != nil {
		writeJSON(w, http.StatusBadRequest, map[string]string{"detail": "Не удалось прочитать файл."})
		return
	}
	defer file.Close()

	// Spool uploaded file to a temp file so we can retry cleanly on Render cold start
	tmp, err := os.CreateTemp("", "ft-upload-*")
	if err != nil {
		writeJSON(w, http.StatusInternalServerError, map[string]string{"detail": "Ошибка временного файла."})
		return
	}
	tmpPath := tmp.Name()
	defer os.Remove(tmpPath)

	n, err := io.Copy(tmp, io.LimitReader(file, maxFileSize+1))
	tmp.Close()
	if err != nil {
		writeJSON(w, http.StatusInternalServerError, map[string]string{"detail": "Ошибка чтения файла."})
		return
	}
	if n > maxFileSize {
		writeJSON(w, http.StatusRequestEntityTooLarge, map[string]string{"detail": "Файл слишком большой. Максимальный размер — 50 МБ."})
		return
	}

	oneTime := r.FormValue("one_time")
	if oneTime != "true" {
		oneTime = "false"
	}

	serverURL := getServerURL()
	client := &http.Client{Timeout: requestTimeout}
	var lastErr string

	uploadProg.set("connecting", 0, 0, n, "Подключение к серверу (первый запуск может занять до 40 сек)...")

	for attempt := 1; attempt <= maxRetries; attempt++ {
		if attempt > 1 {
			uploadProg.set("connecting", 0, 0, n, fmt.Sprintf("Сервер просыпается, повторная попытка (%d/%d)...", attempt, maxRetries))
			time.Sleep(time.Duration(min(attempt*4, 10)) * time.Second)
		}

		// Build multipart body in a pipe so we stream without doubling RAM
		pr, pw := io.Pipe()
		mw := multipart.NewWriter(pw)
		contentType := mw.FormDataContentType()

		go func() {
			defer pw.Close()
			_ = mw.WriteField("one_time", oneTime)
			_ = mw.WriteField("ttl_hours", "24")
			part, err := mw.CreateFormFile("file", header.Filename)
			if err != nil {
				_ = pw.CloseWithError(err)
				return
			}
			f, err := os.Open(tmpPath)
			if err != nil {
				_ = pw.CloseWithError(err)
				return
			}
			defer f.Close()

			cr := &countingReader{
				r:     f,
				total: max(n, 1),
				onChunk: func(read, total int64) {
					pct := float64(read) * 100.0 / float64(total)
					if pct > 100 {
						pct = 100
					}
					msg := fmt.Sprintf("Загрузка файла... %.0f%%", pct)
					if read >= total {
						msg = "Сохранение файла на сервере..."
					}
					uploadProg.set("uploading", pct, read, total, msg)
				},
			}
			if _, err := io.Copy(part, cr); err != nil {
				_ = pw.CloseWithError(err)
				return
			}
			_ = mw.Close()
		}()

		req, err := http.NewRequestWithContext(r.Context(), http.MethodPost, serverURL+"/api/upload", pr)
		if err != nil {
			lastErr = err.Error()
			continue
		}
		req.Header.Set("Content-Type", contentType)

		resp, err := client.Do(req)
		if err != nil {
			lastErr = err.Error()
			continue
		}
		body, _ := io.ReadAll(resp.Body)
		resp.Body.Close()

		if resp.StatusCode == 502 || resp.StatusCode == 503 || resp.StatusCode == 504 {
			lastErr = fmt.Sprintf("HTTP %d", resp.StatusCode)
			continue
		}

		if resp.StatusCode >= 400 {
			uploadProg.set("error", 0, 0, n, "Ошибка загрузки")
			w.Header().Set("Content-Type", "application/json; charset=utf-8")
			w.WriteHeader(resp.StatusCode)
			_, _ = w.Write(body)
			return
		}

		uploadProg.set("done", 100, n, n, "Файл успешно загружен!")
		w.Header().Set("Content-Type", "application/json; charset=utf-8")
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write(body)
		return
	}

	uploadProg.set("error", 0, 0, n, "Не удалось подключиться к серверу")
	writeJSON(w, http.StatusBadGateway, map[string]string{
		"detail": "Не удалось подключиться к серверу: " + lastErr,
	})
}

func doGetWithRetry(ctx context.Context, client *http.Client, url string, onRetry func(attempt int)) (*http.Response, error) {
	var lastErr error
	for attempt := 1; attempt <= maxRetries; attempt++ {
		if attempt > 1 {
			if onRetry != nil {
				onRetry(attempt)
			}
			time.Sleep(time.Duration(min(attempt*4, 10)) * time.Second)
		}
		req, err := http.NewRequestWithContext(ctx, http.MethodGet, url, nil)
		if err != nil {
			return nil, err
		}
		resp, err := client.Do(req)
		if err != nil {
			lastErr = err
			continue
		}
		if resp.StatusCode == 502 || resp.StatusCode == 503 || resp.StatusCode == 504 {
			resp.Body.Close()
			lastErr = fmt.Errorf("HTTP %d", resp.StatusCode)
			continue
		}
		return resp, nil
	}
	return nil, lastErr
}

func handleDownload(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodPost {
		writeJSON(w, http.StatusMethodNotAllowed, map[string]string{"detail": "Method not allowed"})
		return
	}
	var reqBody struct {
		Code string `json:"code"`
	}
	if err := json.NewDecoder(r.Body).Decode(&reqBody); err != nil {
		writeJSON(w, http.StatusBadRequest, map[string]string{"detail": "Некорректный запрос"})
		return
	}
	code := codeCleanRe.ReplaceAllString(strings.TrimSpace(reqBody.Code), "")
	if len(code) < 4 {
		writeJSON(w, http.StatusBadRequest, map[string]string{"detail": "Введите корректный 6-значный код."})
		return
	}

	serverURL := getServerURL()
	client := &http.Client{Timeout: requestTimeout}

	downloadProg.mu.Lock()
	downloadProg.Filename = ""
	downloadProg.SavedPath = ""
	downloadProg.mu.Unlock()
	downloadProg.set("connecting", 0, 0, 0, "Подключение к серверу (первый запуск может занять до 40 сек)...")

	infoResp, err := doGetWithRetry(r.Context(), client, serverURL+"/api/info/"+code, func(attempt int) {
		downloadProg.set("connecting", 0, 0, 0, fmt.Sprintf("Сервер просыпается, повторная попытка (%d/%d)...", attempt, maxRetries))
	})
	if err != nil {
		downloadProg.set("error", 0, 0, 0, "Не удалось подключиться к серверу")
		writeJSON(w, http.StatusBadGateway, map[string]string{"detail": "Не удалось подключиться к серверу: " + err.Error()})
		return
	}
	infoBytes, _ := io.ReadAll(infoResp.Body)
	infoResp.Body.Close()

	if infoResp.StatusCode == http.StatusNotFound {
		downloadProg.set("error", 0, 0, 0, "Файл не найден")
		writeJSON(w, http.StatusNotFound, map[string]string{"detail": "Файл с таким кодом не найден или срок хранения истёк."})
		return
	}
	if infoResp.StatusCode >= 400 {
		downloadProg.set("error", 0, 0, 0, "Ошибка сервера")
		w.Header().Set("Content-Type", "application/json; charset=utf-8")
		w.WriteHeader(infoResp.StatusCode)
		_, _ = w.Write(infoBytes)
		return
	}

	var info struct {
		Filename string `json:"filename"`
		FileSize int64  `json:"file_size"`
	}
	if err := json.Unmarshal(infoBytes, &info); err != nil {
		writeJSON(w, http.StatusInternalServerError, map[string]string{"detail": "Ошибка разбора ответа сервера."})
		return
	}

	downloadProg.mu.Lock()
	downloadProg.Filename = info.Filename
	downloadProg.mu.Unlock()
	downloadProg.set("downloading", 0, 0, info.FileSize, "Скачивание "+info.Filename+"...")

	dlResp, err := doGetWithRetry(r.Context(), client, serverURL+"/api/download/"+code, func(attempt int) {
		downloadProg.set("connecting", 0, 0, info.FileSize, fmt.Sprintf("Повторная попытка скачивания (%d/%d)...", attempt, maxRetries))
	})
	if err != nil {
		downloadProg.set("error", 0, 0, info.FileSize, "Ошибка скачивания")
		writeJSON(w, http.StatusBadGateway, map[string]string{"detail": "Ошибка скачивания: " + err.Error()})
		return
	}
	defer dlResp.Body.Close()

	if dlResp.StatusCode >= 400 {
		downloadProg.set("error", 0, 0, info.FileSize, "Файл недоступен")
		writeJSON(w, dlResp.StatusCode, map[string]string{"detail": "Файл не найден или уже был удалён."})
		return
	}

	total := info.FileSize
	if cl := dlResp.Header.Get("Content-Length"); cl != "" {
		if parsed, err := strconv.ParseInt(cl, 10, 64); err == nil && parsed > 0 {
			total = parsed
		}
	}

	destPath := uniqueDestPath(getDownloadsDir(), info.Filename)
	outFile, err := os.Create(destPath)
	if err != nil {
		downloadProg.set("error", 0, 0, total, "Не удалось создать файл")
		writeJSON(w, http.StatusInternalServerError, map[string]string{"detail": "Не удалось сохранить файл: " + err.Error()})
		return
	}

	cr := &countingReader{
		r:     dlResp.Body,
		total: max(total, 1),
		onChunk: func(read, tot int64) {
			pct := float64(read) * 100.0 / float64(tot)
			if pct > 100 {
				pct = 100
			}
			downloadProg.set("downloading", pct, read, tot, fmt.Sprintf("Скачивание... %.0f%%", pct))
		},
	}

	written, copyErr := io.Copy(outFile, cr)
	closeErr := outFile.Close()
	if copyErr != nil || closeErr != nil {
		_ = os.Remove(destPath)
		downloadProg.set("error", 0, 0, total, "Ошибка записи файла")
		writeJSON(w, http.StatusInternalServerError, map[string]string{"detail": "Ошибка сохранения файла на диск."})
		return
	}

	downloadProg.mu.Lock()
	downloadProg.SavedPath = destPath
	downloadProg.mu.Unlock()
	downloadProg.set("done", 100, written, written, "Файл сохранён!")

	writeJSON(w, http.StatusOK, map[string]any{
		"filename":   info.Filename,
		"file_size":  written,
		"saved_path": destPath,
	})
}

func handleOpenFolder(w http.ResponseWriter, r *http.Request) {
	var body struct {
		Path string `json:"path"`
	}
	if err := json.NewDecoder(r.Body).Decode(&body); err != nil || body.Path == "" {
		writeJSON(w, http.StatusBadRequest, map[string]string{"detail": "No path"})
		return
	}
	if runtime.GOOS == "windows" {
		_ = exec.Command("explorer.exe", "/select,"+filepath.Clean(body.Path)).Start()
	} else {
		_ = exec.Command("xdg-open", filepath.Dir(body.Path)).Start()
	}
	writeJSON(w, http.StatusOK, map[string]bool{"ok": true})
}

func handleOpenFile(w http.ResponseWriter, r *http.Request) {
	var body struct {
		Path string `json:"path"`
	}
	if err := json.NewDecoder(r.Body).Decode(&body); err != nil || body.Path == "" {
		writeJSON(w, http.StatusBadRequest, map[string]string{"detail": "No path"})
		return
	}
	if runtime.GOOS == "windows" {
		_ = exec.Command("cmd", "/c", "start", "", filepath.Clean(body.Path)).Start()
	} else {
		_ = exec.Command("xdg-open", body.Path).Start()
	}
	writeJSON(w, http.StatusOK, map[string]bool{"ok": true})
}

func findAppBrowser() string {
	if runtime.GOOS != "windows" {
		return ""
	}
	candidates := []string{
		filepath.Join(os.Getenv("ProgramFiles(x86)"), "Microsoft", "Edge", "Application", "msedge.exe"),
		filepath.Join(os.Getenv("ProgramFiles"), "Microsoft", "Edge", "Application", "msedge.exe"),
		filepath.Join(os.Getenv("ProgramFiles"), "Google", "Chrome", "Application", "chrome.exe"),
		filepath.Join(os.Getenv("ProgramFiles(x86)"), "Google", "Chrome", "Application", "chrome.exe"),
		filepath.Join(os.Getenv("LocalAppData"), "Google", "Chrome", "Application", "chrome.exe"),
	}
	for _, c := range candidates {
		if c != "" {
			if _, err := os.Stat(c); err == nil {
				return c
			}
		}
	}
	for _, name := range []string{"msedge.exe", "chrome.exe"} {
		if p, err := exec.LookPath(name); err == nil {
			return p
		}
	}
	return ""
}

type lifecycleTracker struct {
	mu               sync.Mutex
	startedAt        time.Time
	everConnected    bool
	lastActivity     time.Time
	closedAt         time.Time
	activeOps        int
	startupGrace     time.Duration
	heartbeatTimeout time.Duration
	closeGrace       time.Duration
}

func newLifecycleTracker(now time.Time, startupGrace, heartbeatTimeout, closeGrace time.Duration) *lifecycleTracker {
	return &lifecycleTracker{
		startedAt:        now,
		lastActivity:     now,
		startupGrace:     startupGrace,
		heartbeatTimeout: heartbeatTimeout,
		closeGrace:       closeGrace,
	}
}

func (l *lifecycleTracker) recordActivity(now time.Time) {
	l.mu.Lock()
	defer l.mu.Unlock()
	l.everConnected = true
	l.lastActivity = now
	l.closedAt = time.Time{}
}

func (l *lifecycleTracker) recordClose(now time.Time) {
	l.mu.Lock()
	defer l.mu.Unlock()
	l.everConnected = true
	l.closedAt = now
}

func (l *lifecycleTracker) beginOp(now time.Time) {
	l.mu.Lock()
	defer l.mu.Unlock()
	l.everConnected = true
	l.lastActivity = now
	l.closedAt = time.Time{}
	l.activeOps++
}

func (l *lifecycleTracker) endOp(now time.Time) {
	l.mu.Lock()
	defer l.mu.Unlock()
	if l.activeOps > 0 {
		l.activeOps--
	}
	l.lastActivity = now
}

func (l *lifecycleTracker) shouldShutdown(now time.Time) (bool, string) {
	l.mu.Lock()
	defer l.mu.Unlock()
	if l.activeOps > 0 {
		return false, ""
	}
	if !l.everConnected {
		if now.Sub(l.startedAt) >= l.startupGrace {
			return true, "startup_grace_expired"
		}
		return false, ""
	}
	if !l.closedAt.IsZero() && now.Sub(l.closedAt) >= l.closeGrace {
		return true, "client_closed"
	}
	if now.Sub(l.lastActivity) >= l.heartbeatTimeout {
		return true, "heartbeat_timeout"
	}
	return false, ""
}

func newAppMux(lc *lifecycleTracker) *http.ServeMux {
	mux := http.NewServeMux()
	mux.HandleFunc("/_ready", func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write([]byte("ok"))
	})
	mux.HandleFunc("/_ping", func(w http.ResponseWriter, r *http.Request) {
		lc.recordActivity(time.Now())
		writeJSON(w, http.StatusOK, map[string]bool{"ok": true})
	})
	mux.HandleFunc("/_close", func(w http.ResponseWriter, r *http.Request) {
		lc.recordClose(time.Now())
		writeJSON(w, http.StatusOK, map[string]bool{"ok": true})
	})
	mux.HandleFunc("/", func(w http.ResponseWriter, r *http.Request) {
		lc.recordActivity(time.Now())
		w.Header().Set("Content-Type", "text/html; charset=utf-8")
		w.Header().Set("Cache-Control", "no-store")
		_, _ = w.Write(uiHTML)
	})
	mux.HandleFunc("/local/config", func(w http.ResponseWriter, r *http.Request) {
		lc.recordActivity(time.Now())
		writeJSON(w, http.StatusOK, map[string]string{
			"server_url":    getServerURL(),
			"downloads_dir": getDownloadsDir(),
		})
	})
	mux.HandleFunc("/local/ping", func(w http.ResponseWriter, r *http.Request) {
		lc.recordActivity(time.Now())
		writeJSON(w, http.StatusOK, map[string]bool{"ok": true})
	})
	mux.HandleFunc("/local/upload", func(w http.ResponseWriter, r *http.Request) {
		lc.beginOp(time.Now())
		defer lc.endOp(time.Now())
		handleUpload(w, r)
	})
	mux.HandleFunc("/local/upload-progress", func(w http.ResponseWriter, r *http.Request) {
		lc.recordActivity(time.Now())
		writeJSON(w, http.StatusOK, uploadProg.snapshot())
	})
	mux.HandleFunc("/local/download", func(w http.ResponseWriter, r *http.Request) {
		lc.beginOp(time.Now())
		defer lc.endOp(time.Now())
		handleDownload(w, r)
	})
	mux.HandleFunc("/local/download-progress", func(w http.ResponseWriter, r *http.Request) {
		lc.recordActivity(time.Now())
		writeJSON(w, http.StatusOK, downloadProg.snapshot())
	})
	mux.HandleFunc("/local/open-folder", func(w http.ResponseWriter, r *http.Request) {
		lc.recordActivity(time.Now())
		handleOpenFolder(w, r)
	})
	mux.HandleFunc("/local/open-file", func(w http.ResponseWriter, r *http.Request) {
		lc.recordActivity(time.Now())
		handleOpenFile(w, r)
	})
	return mux
}

func waitUntilReady(readyURL string, timeout time.Duration) bool {
	client := &http.Client{Timeout: 500 * time.Millisecond}
	deadline := time.Now().Add(timeout)
	for time.Now().Before(deadline) {
		resp, err := client.Get(readyURL)
		if err == nil {
			resp.Body.Close()
			if resp.StatusCode == http.StatusOK {
				return true
			}
		}
		time.Sleep(20 * time.Millisecond)
	}
	return false
}

func main() {
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		os.Exit(1)
	}
	url := "http://" + ln.Addr().String()

	lc := newLifecycleTracker(
		time.Now(),
		60*time.Second,
		15*time.Second,
		2500*time.Millisecond,
	)

	srv := &http.Server{Handler: newAppMux(lc)}
	go func() {
		_ = srv.Serve(ln)
	}()

	// Ensure 127.0.0.1 HTTP server is bound and responding before launching browser.
	_ = waitUntilReady(url+"/_ready", 3*time.Second)

	var profileDir string
	browser := findAppBrowser()
	launched := false
	if browser != "" {
		profileDir, _ = os.MkdirTemp("", "filetransfer-profile-*")
		cmd := exec.Command(
			browser,
			"--app="+url,
			"--window-size=600,690",
			"--user-data-dir="+profileDir,
			"--no-first-run",
			"--no-default-browser-check",
			"--new-window",
		)
		if err := cmd.Start(); err == nil {
			launched = true
			// Reap the launcher process without shutting down the local server:
			// on Windows, Edge/Chrome may hand off to an existing/broker process
			// and exit immediately while the app window stays open.
			go func() {
				_ = cmd.Wait()
			}()
		}
	}

	if !launched && runtime.GOOS == "windows" {
		_ = exec.Command("rundll32", "url.dll,FileProtocolHandler", url).Start()
	}

	ticker := time.NewTicker(250 * time.Millisecond)
	defer ticker.Stop()
	for range ticker.C {
		if done, _ := lc.shouldShutdown(time.Now()); done {
			ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
			_ = srv.Shutdown(ctx)
			cancel()
			if profileDir != "" {
				_ = os.RemoveAll(profileDir)
			}
			return
		}
	}
}
