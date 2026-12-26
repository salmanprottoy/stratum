package httpapi

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"path"
	"strconv"
	"strings"
	"time"

	"github.com/go-chi/chi/v5"
	"github.com/google/uuid"

	"github.com/stratum-project/stratum/services/ingest-api/internal/app"
	"github.com/stratum-project/stratum/services/ingest-api/internal/domain"
	"github.com/stratum-project/stratum/services/ingest-api/internal/tenant"
)

type uploadResponse struct {
	DocumentID uuid.UUID     `json:"document_id"`
	Status     domain.Status `json:"status"`
	Replayed   bool          `json:"replayed"`
}

type documentResponse struct {
	DocumentID    uuid.UUID       `json:"document_id"`
	Filename      string          `json:"filename"`
	ContentType   string          `json:"content_type"`
	ByteSize      int64           `json:"byte_size"`
	Status        domain.Status   `json:"status"`
	ErrorCode     *string         `json:"error_code,omitempty"`
	ExtractedMeta json.RawMessage `json:"extracted_meta"`
	CreatedAt     time.Time       `json:"created_at"`
	UpdatedAt     time.Time       `json:"updated_at"`
}

type documentListResponse struct {
	Documents  []documentResponse `json:"documents"`
	NextCursor *string            `json:"next_cursor"`
}

type retryResponse struct {
	DocumentID uuid.UUID     `json:"document_id"`
	Status     domain.Status `json:"status"`
}

func (s *Server) createDocument(w http.ResponseWriter, r *http.Request) {
	tenantID, ok := tenant.IDFrom(r.Context())
	if !ok {
		writeProblem(w, http.StatusUnauthorized, "unauthorized", "Unauthorized", "No tenant on the request.")
		return
	}
	idempotencyKey := strings.TrimSpace(r.Header.Get("Idempotency-Key"))
	if idempotencyKey == "" {
		writeProblem(w, http.StatusBadRequest, "missing_idempotency_key", "Idempotency-Key required",
			"Every upload must send an Idempotency-Key header.")
		return
	}

	limit := s.MaxUploadBytes
	if limit <= 0 {
		limit = 32 << 20
	}
	r.Body = http.MaxBytesReader(w, r.Body, limit+1<<20)
	if err := r.ParseMultipartForm(limit); err != nil {
		if r.MultipartForm != nil {
			_ = r.MultipartForm.RemoveAll()
		}
		var maxErr *http.MaxBytesError
		if errors.As(err, &maxErr) {
			writeProblem(w, http.StatusRequestEntityTooLarge, "payload_too_large", "Payload too large",
				fmt.Sprintf("The upload exceeds %d bytes.", limit))
			return
		}
		writeProblem(w, http.StatusBadRequest, "invalid_multipart", "Invalid upload", "Send the file as multipart/form-data in the 'file' field.")
		return
	}
	if r.MultipartForm != nil {
		defer func() { _ = r.MultipartForm.RemoveAll() }()
	}
	file, header, err := r.FormFile("file")
	if err != nil {
		writeProblem(w, http.StatusBadRequest, "missing_file", "File required", "Send the file in the 'file' field.")
		return
	}
	defer file.Close()

	if header.Size > limit {
		writeProblem(w, http.StatusRequestEntityTooLarge, "payload_too_large", "Payload too large",
			fmt.Sprintf("The upload exceeds %d bytes.", limit))
		return
	}

	declared := header.Header.Get("Content-Type")
	head := make([]byte, 512)
	n, readErr := io.ReadFull(file, head)
	if readErr != nil && readErr != io.ErrUnexpectedEOF && readErr != io.EOF {
		writeProblem(w, http.StatusBadRequest, "invalid_upload", "Invalid upload", "The file could not be read.")
		return
	}
	head = head[:n]
	sniffed := http.DetectContentType(head)
	contentType, allowed := normalizeContentType(header.Filename, declared, sniffed)
	if !allowed {
		writeProblem(w, http.StatusUnsupportedMediaType, "unsupported_media_type", "Unsupported media type",
			"Supported types are application/pdf, text/plain and text/markdown.")
		return
	}

	body := io.MultiReader(bytes.NewReader(head), file)
	doc, replayed, err := s.Docs.Upload(r.Context(), app.UploadCommand{
		TenantID:       tenantID,
		IdempotencyKey: idempotencyKey,
		Filename:       header.Filename,
		ContentType:    contentType,
		Body:           body,
		CorrelationID:  correlationFrom(r.Context()),
		TraceParent:    traceparentFrom(r.Context()),
	})
	if err != nil {
		s.writeUploadError(w, err)
		return
	}

	status := http.StatusAccepted
	if replayed {
		status = http.StatusOK
	}
	writeJSON(w, status, uploadResponse{DocumentID: doc.ID, Status: doc.Status, Replayed: replayed})
}

func (s *Server) listDocuments(w http.ResponseWriter, r *http.Request) {
	tenantID, _ := tenant.IDFrom(r.Context())
	query := r.URL.Query()
	req := app.ListDocumentsRequest{
		Status: domain.Status(strings.TrimSpace(query.Get("status"))),
		Cursor: strings.TrimSpace(query.Get("cursor")),
	}
	if rawLimit := strings.TrimSpace(query.Get("limit")); rawLimit != "" {
		limit, err := strconv.Atoi(rawLimit)
		if err != nil || limit < 1 || limit > 100 {
			writeProblem(w, http.StatusBadRequest, "invalid_request", "Invalid request", "limit must be an integer between 1 and 100.")
			return
		}
		req.Limit = limit
	}
	page, err := s.Docs.List(r.Context(), tenantID, req)
	if err != nil {
		if errors.Is(err, domain.ErrInvalid) {
			writeProblem(w, http.StatusBadRequest, "invalid_request", "Invalid request", err.Error())
			return
		}
		s.log().Error("list documents", "error", err)
		writeProblem(w, http.StatusInternalServerError, "internal_error", "Internal error", "The documents could not be listed.")
		return
	}
	out := documentListResponse{Documents: make([]documentResponse, 0, len(page.Documents))}
	for _, doc := range page.Documents {
		out.Documents = append(out.Documents, documentResponseFrom(doc))
	}
	if page.NextCursor != "" {
		next := page.NextCursor
		out.NextCursor = &next
	}
	writeJSON(w, http.StatusOK, out)
}

func (s *Server) retryDocument(w http.ResponseWriter, r *http.Request) {
	tenantID, _ := tenant.IDFrom(r.Context())
	documentID, ok := parseDocumentID(w, r)
	if !ok {
		return
	}
	doc, err := s.Docs.Retry(r.Context(), tenantID, documentID, correlationFrom(r.Context()), traceparentFrom(r.Context()))
	if err != nil {
		switch {
		case errors.Is(err, domain.ErrNotFound):
			writeDocumentNotFound(w)
		case errors.Is(err, domain.ErrNotFailed):
			writeProblem(w, http.StatusConflict, "document_not_failed", "Document not failed", "Only a FAILED document can be retried.")
		default:
			s.log().Error("retry document", "error", err)
			writeProblem(w, http.StatusInternalServerError, "internal_error", "Internal error", "The document could not be retried.")
		}
		return
	}
	writeJSON(w, http.StatusAccepted, retryResponse{DocumentID: doc.ID, Status: doc.Status})
}

func (s *Server) getDocument(w http.ResponseWriter, r *http.Request) {
	tenantID, _ := tenant.IDFrom(r.Context())
	documentID, ok := parseDocumentID(w, r)
	if !ok {
		return
	}
	doc, err := s.Docs.Get(r.Context(), tenantID, documentID)
	if err != nil {
		if errors.Is(err, domain.ErrNotFound) {
			writeDocumentNotFound(w)
			return
		}
		s.log().Error("get document", "error", err)
		writeProblem(w, http.StatusInternalServerError, "internal_error", "Internal error", "The document could not be loaded.")
		return
	}
	writeJSON(w, http.StatusOK, documentResponseFrom(doc))
}

func documentResponseFrom(doc domain.Document) documentResponse {
	meta := json.RawMessage(`{}`)
	if len(doc.ExtractedMeta) > 0 && json.Valid(doc.ExtractedMeta) {
		meta = json.RawMessage(doc.ExtractedMeta)
	}
	return documentResponse{
		DocumentID:    doc.ID,
		Filename:      doc.Filename,
		ContentType:   doc.ContentType,
		ByteSize:      doc.ByteSize,
		Status:        doc.Status,
		ErrorCode:     doc.ErrorCode,
		ExtractedMeta: meta,
		CreatedAt:     doc.CreatedAt,
		UpdatedAt:     doc.UpdatedAt,
	}
}

func (s *Server) deleteDocument(w http.ResponseWriter, r *http.Request) {
	tenantID, _ := tenant.IDFrom(r.Context())
	documentID, ok := parseDocumentID(w, r)
	if !ok {
		return
	}
	if err := s.Docs.Delete(r.Context(), tenantID, documentID); err != nil {
		if errors.Is(err, domain.ErrNotFound) {
			writeDocumentNotFound(w)
			return
		}
		s.log().Error("delete document", "error", err)
		writeProblem(w, http.StatusInternalServerError, "internal_error", "Internal error", "The document could not be deleted.")
		return
	}
	w.WriteHeader(http.StatusNoContent)
}

func parseDocumentID(w http.ResponseWriter, r *http.Request) (uuid.UUID, bool) {
	documentID, err := uuid.Parse(chi.URLParam(r, "id"))
	if err != nil {
		writeProblem(w, http.StatusBadRequest, "invalid_id", "Invalid document ID", "The document ID must be a UUID.")
		return uuid.Nil, false
	}
	return documentID, true
}

func writeDocumentNotFound(w http.ResponseWriter) {
	writeProblem(w, http.StatusNotFound, "not_found", "Not found", "No document with that ID exists for this tenant.")
}

func (s *Server) writeUploadError(w http.ResponseWriter, err error) {
	switch {
	case errors.Is(err, domain.ErrInvalid):
		writeProblem(w, http.StatusBadRequest, "invalid_request", "Invalid request", err.Error())
	case errors.Is(err, domain.ErrTooLarge):
		writeProblem(w, http.StatusRequestEntityTooLarge, "payload_too_large", "Payload too large", "The upload exceeds the configured limit.")
	case errors.Is(err, domain.ErrUploadQuota):
		writeProblem(w, http.StatusTooManyRequests, "upload_quota_exceeded", "Upload quota exceeded", "The tenant has reached its configured upload quota.")
	case errors.Is(err, domain.ErrIdempotencyConflict):
		writeProblem(w, http.StatusUnprocessableEntity, "idempotency_conflict", "Idempotency conflict",
			"This Idempotency-Key was already used with different content.")
	default:
		s.log().Error("upload document", "error", err)
		writeProblem(w, http.StatusInternalServerError, "internal_error", "Internal error", "The upload could not be completed.")
	}
}

// normalizeContentType prefers the filename extension when the client sends a
// generic type, then falls back to content sniffing.
func normalizeContentType(filename, declared, sniffed string) (string, bool) {
	if i := strings.Index(declared, ";"); i >= 0 {
		declared = strings.TrimSpace(declared[:i])
	}
	ext := strings.ToLower(path.Ext(filename))
	if declared == "" || declared == "application/octet-stream" || declared == "binary/octet-stream" {
		switch ext {
		case ".pdf":
			declared = "application/pdf"
		case ".md", ".markdown":
			declared = "text/markdown"
		case ".txt":
			declared = "text/plain"
		default:
			declared = sniffed
		}
	}
	if declared == "text/x-markdown" {
		declared = "text/markdown"
	}
	switch declared {
	case "application/pdf", "text/plain", "text/markdown":
		return declared, true
	}
	return declared, false
}
