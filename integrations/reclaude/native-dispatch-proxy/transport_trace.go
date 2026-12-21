package main

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"net"
	"os"
	"path/filepath"
	"syscall"
	"time"
)

type transferReader struct {
	io.ReadCloser
	bytes int64
	err   error
}

func (r *transferReader) Read(p []byte) (int, error) {
	n, err := r.ReadCloser.Read(p)
	r.bytes += int64(n)
	if err != nil && err != io.EOF {
		r.err = err
	}
	return n, err
}

type transferWriter struct {
	io.Writer
	bytes int64
	err   error
}

func (w *transferWriter) Write(p []byte) (int, error) {
	n, err := w.Writer.Write(p)
	w.bytes += int64(n)
	if err != nil {
		w.err = err
	}
	return n, err
}

func transportClass(err error) string {
	var network net.Error
	switch {
	case errors.Is(err, context.Canceled):
		return "canceled"
	case errors.As(err, &network) && network.Timeout():
		return "timeout"
	case errors.Is(err, syscall.ECONNRESET), errors.Is(err, syscall.ECONNABORTED):
		return "connection_reset"
	case errors.Is(err, syscall.EPIPE):
		return "broken_pipe"
	case errors.Is(err, io.ErrUnexpectedEOF):
		return "unexpected_eof"
	case errors.Is(err, net.ErrClosed), errors.Is(err, io.ErrClosedPipe):
		return "closed"
	default:
		return "other"
	}
}

// This is a transport diagnostic, never a final-usage or billing receipt.
// No provider/client error string, headers, URL or content crosses this boundary.
// A consumed request emits at most two bounded records; denied retries emit none.
func (g *Gate) recordTransport(grantID string, body []byte, started time.Time, status int, stage string, err error, readBytes, writtenBytes int64) {
	if status < 400 && (stage == "response_headers" || stage == "provider_body") {
		g.recordFirstError(grantID, status, "transport")
	}
	hash := sha256.Sum256(body)
	data, _ := json.Marshal(map[string]any{
		"version": 1, "grant_id": grantID, "request_sha256": hex.EncodeToString(hash[:]), "at_ms": started.UnixMilli(),
		"stage": stage, "class": transportClass(err), "status": status,
		"provider_bytes": readBytes, "downstream_bytes": writtenBytes, "elapsed_ms": time.Since(started).Milliseconds(),
	})
	file, openError := os.OpenFile(filepath.Join(g.Directory, "transport-errors.safe.jsonl"), os.O_WRONLY|os.O_CREATE|os.O_APPEND|syscall.O_NOFOLLOW, 0600)
	if openError != nil {
		g.TraceFailures.Add(1)
		return
	}
	defer file.Close()
	if _, writeError := file.Write(append(data, '\n')); writeError != nil {
		g.TraceFailures.Add(1)
	} else if file.Sync() != nil {
		g.TraceFailures.Add(1)
	}
}

// This sidecar describes only the first response headers of a consumed grant.
// Its absence cannot authorize another POST or establish a billing outcome.
func (g *Gate) recordGatewayError(id string, status int) {
	file, err := os.OpenFile(filepath.Join(g.Directory, id+".gateway-error.json"), os.O_WRONLY|os.O_CREATE|os.O_EXCL, 0600)
	if err != nil {
		g.TraceFailures.Add(1)
		return
	}
	defer file.Close()
	if err := json.NewEncoder(file).Encode(struct {
		ID     string `json:"id"`
		Status int    `json:"status"`
	}{id, status}); err != nil || file.Sync() != nil {
		g.TraceFailures.Add(1)
	}
}

// No upstream headers, message or body. Only a spent grant can reach this
// point. Later local retry denials must never stand in for an upstream error.
func (g *Gate) recordFirstError(id string, status int, phase string) {
	if !uuidPattern.MatchString(id) {
		return
	}
	file, err := os.OpenFile(filepath.Join(g.Directory, id+".first-error.json"), os.O_WRONLY|os.O_CREATE|os.O_EXCL, 0600)
	if err != nil {
		if !os.IsExist(err) {
			g.TraceFailures.Add(1)
		}
		return
	}
	defer file.Close()
	if err := json.NewEncoder(file).Encode(map[string]any{"id": id, "status": status, "phase": phase}); err != nil || file.Sync() != nil {
		g.TraceFailures.Add(1)
	}
}
