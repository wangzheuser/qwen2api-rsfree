package server

// OpenAI 兼容的 Videos API（/v1/videos）适配层。
//
// 背景（2026-12-21）：magpie 这类客户端会把模型列表里标了 `"kind":"video"`
// 的自定义供应商模型按 OpenAI Videos API 调用：
//
//	POST   /v1/videos              → {id, object:"video", status, ...}
//	GET    /v1/videos/{id}         → 同一个对象（轮询状态）
//	GET    /v1/videos/{id}/content → 成片字节
//	DELETE /v1/videos/{id}         → {id, object:"video", deleted:true}
//
// rsfree 原来的 /v1/videos 是 410 下线应答（视频统一走方舟原生
// /api/v3/contents/generations/tasks）。这里补一个**薄适配层**：把 OpenAI
// 形状的请求翻成方舟 canonical 请求，内部复用同一套校验
// （validateVideoRequest）与创建（createVideo）逻辑 —— 不复制业务，
// 只做协议翻译；方舟端点的行为不变。

import (
	"encoding/json"
	"io"
	"math"
	"net/http"
	"net/http/httptest"
	"strconv"
	"strings"
	"time"

	"github.com/yuanjie-ai/qwen2api/internal/reqlog"
	"github.com/yuanjie-ai/qwen2api/internal/upstream"
)

// handleOpenAIVideoCreate `POST /v1/videos`（OpenAI Videos API 形状）。
func (s *Server) handleOpenAIVideoCreate(w http.ResponseWriter, r *http.Request) {
	start := time.Now()
	entry := reqlog.Entry{
		ID: "vid-" + upstream.UUID()[:8], Path: "/v1/videos",
		ClientIP: clientIP(r), UserAgent: truncateUA(r.UserAgent()),
	}

	raw, err := io.ReadAll(io.LimitReader(r.Body, videoMaxBody))
	if err != nil {
		writeError(w, http.StatusBadRequest, "invalid_request_error", "读取请求体失败："+err.Error())
		return
	}
	var in struct {
		Model           string          `json:"model"`
		Prompt          string          `json:"prompt"`
		Seconds         json.RawMessage `json:"seconds"`
		Size            string          `json:"size"`
		InputReference  json.RawMessage `json:"input_reference"`
		LastFrame       json.RawMessage `json:"last_frame"`
		ReferenceImages json.RawMessage `json:"reference_images"`
	}
	if err := json.Unmarshal(raw, &in); err != nil {
		writeError(w, http.StatusBadRequest, "invalid_request_error", "请求体不是合法 JSON："+err.Error())
		return
	}

	req := &VideoRequest{Model: strings.TrimSpace(in.Model)}
	if p := strings.TrimSpace(in.Prompt); p != "" {
		req.Content = append(req.Content, VideoContent{Type: "text", Text: p})
	}
	// 参考图：input_reference → 首帧；last_frame → 尾帧；reference_images → 参考图。
	addImages := func(raw json.RawMessage, role string) {
		for _, u := range openAIImageURLs(raw) {
			req.Content = append(req.Content, VideoContent{
				Type: "image_url", ImageURL: &VideoAssetRef{URL: u}, Role: role,
			})
		}
	}
	addImages(in.InputReference, "first_frame")
	addImages(in.LastFrame, "last_frame")
	addImages(in.ReferenceImages, "reference_image")

	if res, ratio := parseOpenAIVideoSize(in.Size); res != "" || ratio != "" {
		req.Resolution = res
		req.Ratio = ratio
	}
	if d := parseOpenAIVideoSeconds(in.Seconds); d != nil {
		req.Duration = d
	}

	plan, rej := s.validateVideoRequest(req)
	if rej != nil {
		writeError(w, http.StatusBadRequest, "invalid_request_error", rej.Message)
		return
	}

	// 复用方舟创建路径（选号 / 积分 / 幂等 / 回调都在 createVideo 里）。
	// 它写的是方舟形状 {"id":...}，用 recorder 接住再翻成 OpenAI Video 对象。
	rec := httptest.NewRecorder()
	s.createVideo(rec, r, plan, &entry, start)
	if v := rec.Header().Get("X-Qwen2API-Warnings"); v != "" {
		w.Header().Set("X-Qwen2API-Warnings", v)
	}
	if rec.Code != http.StatusOK {
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(rec.Code)
		_, _ = w.Write(rec.Body.Bytes())
		return
	}
	var created struct {
		ID string `json:"id"`
	}
	_ = json.Unmarshal(rec.Body.Bytes(), &created)
	if created.ID == "" {
		writeError(w, http.StatusBadGateway, "upstream_error", "创建成功但没有返回任务 id")
		return
	}
	if vrec, ok := s.videos.Get(created.ID); ok {
		writeJSON(w, http.StatusOK, openAIVideoObject(vrec))
		return
	}
	writeJSON(w, http.StatusOK, map[string]any{
		"id": created.ID, "object": "video", "status": "queued",
		"model": plan.EchoModel, "created_at": time.Now().Unix(),
	})
}

// handleOpenAIVideoGet `GET /v1/videos/{id}`。
func (s *Server) handleOpenAIVideoGet(w http.ResponseWriter, r *http.Request) {
	id := r.PathValue("id")
	rec, ok := s.videos.Get(id)
	if !ok {
		writeError(w, http.StatusNotFound, "invalid_request_error", "未知的 video id（本地记录保留 8 天）")
		return
	}
	force := r.URL.Query().Get("refresh") == "1"
	rec = s.refreshVideo(rec, force)
	writeJSON(w, http.StatusOK, openAIVideoObject(rec))
}

// handleOpenAIVideoContent `GET /v1/videos/{id}/content` —— 成片字节。
func (s *Server) handleOpenAIVideoContent(w http.ResponseWriter, r *http.Request) {
	id := r.PathValue("id")
	rec, ok := s.videos.Get(id)
	if !ok {
		writeError(w, http.StatusNotFound, "invalid_request_error", "未知的 video id")
		return
	}
	rec = s.refreshVideo(rec, false)
	if rec.Status != VideoStatusSucceeded || rec.VideoURL == "" {
		writeError(w, http.StatusConflict, "invalid_request_error",
			"任务还没有产物（status="+rec.Status+"）")
		return
	}
	data, err := fetchMedia(r.Context(), rec.VideoURL)
	if err != nil {
		writeError(w, http.StatusBadGateway, "upstream_error", "取回产物失败："+err.Error())
		return
	}
	w.Header().Set("Content-Type", "video/mp4")
	w.Header().Set("Content-Length", strconv.Itoa(len(data)))
	w.Header().Set("Content-Disposition", `inline; filename="`+id+`.mp4"`)
	_, _ = w.Write(data)
}

// handleOpenAIVideoDelete `DELETE /v1/videos/{id}`。
//
// 与方舟端点同一纪律：本上游没有取消端点，非终态明确拒绝，绝不假装取消成功。
func (s *Server) handleOpenAIVideoDelete(w http.ResponseWriter, r *http.Request) {
	id := r.PathValue("id")
	rec, ok := s.videos.Get(id)
	if !ok {
		writeError(w, http.StatusNotFound, "invalid_request_error", "未知的 video id")
		return
	}
	if !IsTerminalVideoStatus(rec.Status) {
		writeError(w, http.StatusBadRequest, "invalid_request_error",
			"本上游没有取消端点：status="+rec.Status+" 的任务无法取消，只能等它终态")
		return
	}
	s.videos.Delete(id)
	writeJSON(w, http.StatusOK, map[string]any{"id": id, "object": "video", "deleted": true})
}

// openAIVideoObject 把内部任务记录翻成 OpenAI Video 对象。
//
// 状态映射：queued→queued；running/polishing→in_progress；succeeded→completed；
// failed/expired/cancelled→failed。progress 只给 0 / 100（上游没有真实进度）。
func openAIVideoObject(rec *videoRecord) map[string]any {
	status := "queued"
	switch rec.Status {
	case VideoStatusQueued:
		status = "queued"
	case VideoStatusRunning, VideoStatusPolishing:
		status = "in_progress"
	case VideoStatusSucceeded:
		status = "completed"
	default: // failed / expired / cancelled
		status = "failed"
	}
	out := map[string]any{
		"id":         rec.ID,
		"object":     "video",
		"created_at": rec.CreatedAt,
		"status":     status,
		"model":      rec.Model,
	}
	if rec.Duration > 0 {
		out["seconds"] = strconv.Itoa(rec.Duration)
	}
	if sz := openAIVideoSize(rec.Resolution, rec.Ratio); sz != "" {
		out["size"] = sz
	}
	if status == "completed" {
		out["progress"] = 100
	} else {
		out["progress"] = 0
	}
	if status == "failed" {
		code := rec.ErrCode
		if code == "" {
			code = "upstream_failed"
		}
		out["error"] = map[string]any{"code": code, "message": rec.ErrMsg}
	} else {
		out["error"] = nil
	}
	return out
}

// openAIVideoSize 由 resolution（720P/1080P）+ ratio 算出 OpenAI 的 size 串（WxH）。
func openAIVideoSize(resolution, ratio string) string {
	short := 0
	switch strings.ToUpper(strings.TrimSpace(resolution)) {
	case "720P":
		short = 720
	case "1080P":
		short = 1080
	default:
		return ""
	}
	r := strings.TrimSpace(ratio)
	if r == "" || strings.EqualFold(r, "adaptive") || strings.EqualFold(r, "original") {
		r = "16:9"
	}
	parts := strings.SplitN(r, ":", 2)
	if len(parts) != 2 {
		return ""
	}
	w, err1 := strconv.Atoi(parts[0])
	h, err2 := strconv.Atoi(parts[1])
	if err1 != nil || err2 != nil || w <= 0 || h <= 0 {
		return ""
	}
	if w >= h {
		return strconv.Itoa(short*w/h) + "x" + strconv.Itoa(short)
	}
	return strconv.Itoa(short) + "x" + strconv.Itoa(short*h/w)
}

// parseOpenAIVideoSize 把 OpenAI 的 size 翻成（resolution, ratio）。
//
// 支持三种写法：像素 "1280x720"、分辨率 "720P"/"1080P"、比例 "16:9"。
// 认不出就返回空（用配置默认），不拒绝 —— size 是可选参数。
func parseOpenAIVideoSize(size string) (resolution, ratio string) {
	s := strings.ToLower(strings.TrimSpace(size))
	if s == "" {
		return "", ""
	}
	if strings.Contains(s, "x") {
		parts := strings.SplitN(s, "x", 2)
		w, err1 := strconv.Atoi(strings.TrimSpace(parts[0]))
		h, err2 := strconv.Atoi(strings.TrimSpace(parts[1]))
		if err1 == nil && err2 == nil && w > 0 && h > 0 {
			short := w
			if h < short {
				short = h
			}
			if short <= 720 {
				resolution = "720P"
			} else {
				resolution = "1080P"
			}
			return resolution, ratioOf(w, h)
		}
	}
	if s == "720p" || s == "1080p" {
		return strings.ToUpper(s), ""
	}
	if strings.Contains(s, ":") {
		return "", s
	}
	return "", ""
}

// ratioOf 按像素宽高比匹配上游支持的比例（16:9 / 9:16 / 1:1 / 4:3 / 3:4）。
func ratioOf(w, h int) string {
	f := float64(w) / float64(h)
	cands := []struct {
		name string
		v    float64
	}{
		{"16:9", 16.0 / 9.0}, {"9:16", 9.0 / 16.0}, {"1:1", 1},
		{"4:3", 4.0 / 3.0}, {"3:4", 3.0 / 4.0},
	}
	best, bestDiff := "", 1.0
	for _, c := range cands {
		if d := math.Abs(f - c.v); d < bestDiff {
			best, bestDiff = c.name, d
		}
	}
	if bestDiff > 0.05 {
		return ""
	}
	return best
}

// parseOpenAIVideoSeconds 把 OpenAI 的 seconds（字符串或数字）折到 5/10/15 档位。
//
// 上游只支持 5/10/15 秒；OpenAI 客户端可能传 4/8/12 之类的值 —— 取最接近的
// 合法档位（<=5→5、<=10→10、其余→15），不拒绝：秒数是可选参数。
func parseOpenAIVideoSeconds(raw json.RawMessage) *int {
	s := strings.Trim(strings.TrimSpace(string(raw)), `"`)
	if s == "" || s == "null" {
		return nil
	}
	n, err := strconv.Atoi(s)
	if err != nil || n <= 0 {
		return nil
	}
	switch {
	case n <= 5:
		n = 5
	case n <= 10:
		n = 10
	default:
		n = 15
	}
	return &n
}

// openAIImageURLs 从 OpenAI 的图片字段里取出所有 URL（字符串 / 数组 / 对象都认）。
func openAIImageURLs(raw json.RawMessage) []string {
	s := strings.TrimSpace(string(raw))
	if s == "" || s == "null" {
		return nil
	}
	var one string
	if json.Unmarshal(raw, &one) == nil {
		if u := strings.TrimSpace(one); u != "" {
			return []string{u}
		}
		return nil
	}
	var list []json.RawMessage
	if json.Unmarshal(raw, &list) == nil {
		out := make([]string, 0, len(list))
		for _, item := range list {
			out = append(out, openAIImageURLs(item)...)
		}
		return out
	}
	var obj struct {
		URL      string `json:"url"`
		ImageURL any    `json:"image_url"`
	}
	if json.Unmarshal(raw, &obj) == nil {
		if obj.URL != "" {
			return []string{obj.URL}
		}
		if u, ok := obj.ImageURL.(string); ok && u != "" {
			return []string{u}
		}
		if m, ok := obj.ImageURL.(map[string]any); ok {
			if u, _ := m["url"].(string); u != "" {
				return []string{u}
			}
		}
	}
	return nil
}
