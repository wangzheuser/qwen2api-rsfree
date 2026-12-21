package server

// OpenAI 兼容的 Videos API（/v1/videos）适配层测试 + /v1/models 的 kind 字段。

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

// TestOpenAIVideoCreateGet OpenAI /v1/videos：创建 → 查询状态映射。
func TestOpenAIVideoCreateGet(t *testing.T) {
	up := newVideoUpstream(t, 100)
	h := newVideoServer(t, up, nil)

	body := `{"model":"happyhorse11","prompt":"a cat running","seconds":"5","size":"1280x720"}`
	rec := httptest.NewRecorder()
	h.ServeHTTP(rec, httptest.NewRequest(http.MethodPost, "/v1/videos", strings.NewReader(body)))
	if rec.Code != http.StatusOK {
		t.Fatalf("create: %d %s", rec.Code, rec.Body.String())
	}
	var obj map[string]any
	if err := json.Unmarshal(rec.Body.Bytes(), &obj); err != nil {
		t.Fatalf("解析创建响应失败: %v", err)
	}
	id, _ := obj["id"].(string)
	if id == "" || obj["object"] != "video" || obj["status"] != "queued" {
		t.Fatalf("创建响应不对: %v", obj)
	}
	if obj["model"] != "happyhorse11" || obj["seconds"] != "5" || obj["size"] != "1280x720" {
		t.Fatalf("字段不对: %v", obj)
	}

	get := func() map[string]any {
		r := httptest.NewRecorder()
		h.ServeHTTP(r, httptest.NewRequest(http.MethodGet, "/v1/videos/"+id+"?refresh=1", nil))
		if r.Code != http.StatusOK {
			t.Fatalf("get: %d %s", r.Code, r.Body.String())
		}
		var out map[string]any
		_ = json.Unmarshal(r.Body.Bytes(), &out)
		return out
	}

	up.setStatus("RUNNING", "")
	if got := get(); got["status"] != "in_progress" {
		t.Fatalf("RUNNING 应映射 in_progress，得到 %v", got["status"])
	}

	up.setStatus("SUCCESS", "https://cdn.example/v.mp4")
	got := get()
	if got["status"] != "completed" {
		t.Fatalf("SUCCESS 应映射 completed，得到 %v", got["status"])
	}
	if got["progress"] != float64(100) {
		t.Fatalf("完成时 progress 应为 100，得到 %v", got["progress"])
	}

	// 终态后 DELETE 成功
	rd := httptest.NewRecorder()
	h.ServeHTTP(rd, httptest.NewRequest(http.MethodDelete, "/v1/videos/"+id, nil))
	if rd.Code != http.StatusOK {
		t.Fatalf("delete: %d %s", rd.Code, rd.Body.String())
	}
	if !strings.Contains(rd.Body.String(), `"deleted":true`) {
		t.Fatalf("delete 响应不对: %s", rd.Body.String())
	}
}

// TestOpenAIVideoUnknownID 未知 id 返回 404（不再是 410）。
func TestOpenAIVideoUnknownID(t *testing.T) {
	up := newVideoUpstream(t, 100)
	h := newVideoServer(t, up, nil)
	for _, method := range []string{http.MethodGet, http.MethodDelete} {
		rec := httptest.NewRecorder()
		h.ServeHTTP(rec, httptest.NewRequest(method, "/v1/videos/cgt-nope", nil))
		if rec.Code != http.StatusNotFound {
			t.Fatalf("%s 未知 id 应 404，得到 %d: %s", method, rec.Code, rec.Body.String())
		}
	}
}

// TestMediaModelsKind /v1/models 的图片/视频条目带 kind（magpie 靠它识别）。
func TestMediaModelsKind(t *testing.T) {
	up := newVideoUpstream(t, 100)
	h := newVideoServer(t, up, nil)

	rec := httptest.NewRecorder()
	h.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "/v1/models", nil))
	if rec.Code != http.StatusOK {
		t.Fatalf("/v1/models: %d %s", rec.Code, rec.Body.String())
	}
	var out struct {
		Data []map[string]any `json:"data"`
	}
	if err := json.Unmarshal(rec.Body.Bytes(), &out); err != nil {
		t.Fatalf("解析 /v1/models 失败: %v", err)
	}
	got := map[string]string{}
	for _, m := range out.Data {
		if k, _ := m["kind"].(string); k != "" {
			id, _ := m["id"].(string)
			got[id] = k
		}
	}
	want := map[string]string{"happyhorse11": "video", "qwen-image-3.0": "image"}
	for id, k := range want {
		if got[id] != k {
			t.Fatalf("模型 %s 的 kind=%q，期望 %q（全部 kind: %v）", id, got[id], k, got)
		}
	}
	// 文本模型不应带 kind（避免被客户端当成生成模型）
	for id, k := range got {
		if id != "happyhorse11" && id != "qwen-image-3.0" {
			t.Fatalf("非生成模型 %s 不应有 kind=%q", id, k)
		}
	}
}

// TestParseOpenAIVideoSize size 的三种写法。
func TestParseOpenAIVideoSize(t *testing.T) {
	cases := []struct {
		in, res, ratio string
	}{
		{"1280x720", "720P", "16:9"},
		{"1920x1080", "1080P", "16:9"},
		{"720x1280", "720P", "9:16"},
		{"1080x1920", "1080P", "9:16"},
		{"720P", "720P", ""},
		{"16:9", "", "16:9"},
		{"", "", ""},
		{"garbage", "", ""},
	}
	for _, c := range cases {
		res, ratio := parseOpenAIVideoSize(c.in)
		if res != c.res || ratio != c.ratio {
			t.Fatalf("parseOpenAIVideoSize(%q) = (%q,%q)，期望 (%q,%q)", c.in, res, ratio, c.res, c.ratio)
		}
	}
}

// TestParseOpenAIVideoSeconds seconds 折到 5/10/15。
func TestParseOpenAIVideoSeconds(t *testing.T) {
	cases := map[string]int{"5": 5, "4": 5, "10": 10, "8": 10, "15": 15, "12": 15}
	for in, want := range cases {
		got := parseOpenAIVideoSeconds(json.RawMessage(`"` + in + `"`))
		if got == nil || *got != want {
			t.Fatalf("seconds=%s 应折到 %d，得到 %v", in, want, got)
		}
	}
	if got := parseOpenAIVideoSeconds(json.RawMessage(`null`)); got != nil {
		t.Fatalf("null 应返回 nil，得到 %v", *got)
	}
}
