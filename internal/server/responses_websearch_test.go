package server

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

type webSearchResp struct {
	Status string `json:"status"`
	Output []struct {
		Type   string `json:"type"`
		Action *struct {
			Type    string `json:"type"`
			Query   string `json:"query"`
			Sources []struct {
				Type string `json:"type"`
				URL  string `json:"url"`
			} `json:"sources"`
		} `json:"action"`
		Content []struct {
			Type string `json:"type"`
			Text string `json:"text"`
		} `json:"content"`
	} `json:"output"`
}

func postResponses(t *testing.T, h http.Handler, body string) *httptest.ResponseRecorder {
	t.Helper()
	rec := httptest.NewRecorder()
	h.ServeHTTP(rec, httptest.NewRequest(http.MethodPost, "/v1/responses", strings.NewReader(body)))
	return rec
}

// TestResponsesBuiltinWebSearch OpenAI Responses 的内置 web_search 工具
// 不能再报 tools[0].name="" 400：它被识别为联网搜索，走上游 auto_search，
// 响应里补 web_search_call（query + 来源 URL）。
func TestResponsesBuiltinWebSearch(t *testing.T) {
	up := newFakeUpstream(t, 0)
	up.frames = answerFrames("今日科技新闻：https://example.com/a 和 https://example.com/b 。")
	h := newTestServer(t, up, 1, nil)

	body := `{"model":"qwen4-max","instructions":"You are a web search tool.",
		"input":"Search the web for: github crca repository",
		"tools":[{"type":"web_search"}]}`
	rec := postResponses(t, h, body)
	if rec.Code != 200 {
		t.Fatalf("状态码 %d: %s", rec.Code, rec.Body.String())
	}

	var resp webSearchResp
	if err := json.Unmarshal(rec.Body.Bytes(), &resp); err != nil {
		t.Fatalf("响应不是 JSON: %v\n%s", err, rec.Body.String())
	}
	if len(resp.Output) < 2 || resp.Output[0].Type != "web_search_call" || resp.Output[1].Type != "message" {
		t.Fatalf("output 应为 web_search_call + message: %+v", resp.Output)
	}
	a := resp.Output[0].Action
	if a == nil || a.Type != "search" || a.Query != "github crca repository" {
		t.Fatalf("web_search_call.action 不对: %+v", a)
	}
	if len(a.Sources) != 2 || a.Sources[0].URL != "https://example.com/a" || a.Sources[1].URL != "https://example.com/b" {
		t.Fatalf("来源 URL 提取不对: %+v", a.Sources)
	}
	if len(resp.Output[1].Content) == 0 || !strings.Contains(resp.Output[1].Content[0].Text, "https://example.com/a") {
		t.Fatalf("message 文本丢了: %+v", resp.Output[1])
	}

	// 搜索提示必须真的进了上游 prompt（否则模型不一定触发 auto_search）。
	submitted, _ := json.Marshal(up.gotSubmit)
	if !strings.Contains(string(submitted), "联网搜索") {
		t.Fatalf("上游 prompt 未包含联网搜索提示: %s", submitted)
	}
}

// TestResponsesBuiltinWebSearchPreview web_search_preview 同样是内置工具。
func TestResponsesBuiltinWebSearchPreview(t *testing.T) {
	up := newFakeUpstream(t, 0)
	up.frames = answerFrames("结果见 https://example.com/x")
	h := newTestServer(t, up, 1, nil)

	rec := postResponses(t, h, `{"model":"qwen4-max","input":"Search the web for: qwen","tools":[{"type":"web_search_preview"}]}`)
	if rec.Code != 200 {
		t.Fatalf("状态码 %d: %s", rec.Code, rec.Body.String())
	}
	var resp webSearchResp
	if err := json.Unmarshal(rec.Body.Bytes(), &resp); err != nil {
		t.Fatalf("响应不是 JSON: %v", err)
	}
	if len(resp.Output) == 0 || resp.Output[0].Type != "web_search_call" {
		t.Fatalf("缺 web_search_call: %+v", resp.Output)
	}
}

// TestResponsesWebSearchWithFunction 内置 web_search 与客户端函数工具混用：
// 函数工具仍走模拟校验，内置工具不再导致 400。
func TestResponsesWebSearchWithFunction(t *testing.T) {
	up := newFakeUpstream(t, 0)
	up.frames = answerFrames("答案 https://example.com/m")
	h := newTestServer(t, up, 1, nil)

	body := `{"model":"qwen4-max","input":"Search the web for: go release",
		"tools":[{"type":"web_search"},{"type":"function","name":"get_weather","parameters":{"type":"object"}}]}`
	rec := postResponses(t, h, body)
	if rec.Code != 200 {
		t.Fatalf("状态码 %d: %s", rec.Code, rec.Body.String())
	}
	submitted, _ := json.Marshal(up.gotSubmit)
	if !strings.Contains(string(submitted), "get_weather") {
		t.Fatalf("函数工具协议没进 prompt: %s", submitted)
	}
	var resp webSearchResp
	if err := json.Unmarshal(rec.Body.Bytes(), &resp); err != nil {
		t.Fatalf("响应不是 JSON: %v", err)
	}
	if len(resp.Output) < 2 || resp.Output[0].Type != "web_search_call" || resp.Output[1].Type != "message" {
		t.Fatalf("output 应为 web_search_call + message: %+v", resp.Output)
	}
}

// TestResponsesOtherBuiltinIgnored 其它内置工具（file_search 等）直接忽略，
// 既不 400 也不当成函数工具。
func TestResponsesOtherBuiltinIgnored(t *testing.T) {
	up := newFakeUpstream(t, 0)
	up.frames = answerFrames("普通回答")
	h := newTestServer(t, up, 1, nil)

	rec := postResponses(t, h, `{"model":"qwen4-max","input":"hi","tools":[{"type":"file_search"}]}`)
	if rec.Code != 200 {
		t.Fatalf("状态码 %d: %s", rec.Code, rec.Body.String())
	}
	var resp webSearchResp
	if err := json.Unmarshal(rec.Body.Bytes(), &resp); err != nil {
		t.Fatalf("响应不是 JSON: %v", err)
	}
	for _, it := range resp.Output {
		if it.Type == "web_search_call" {
			t.Fatalf("file_search 不该生成 web_search_call: %+v", resp.Output)
		}
	}
}

// TestResponsesWebSearchCallHistory web_search_call 回放项不该被当成一条空 user 消息。
func TestResponsesWebSearchCallHistory(t *testing.T) {
	up := newFakeUpstream(t, 0)
	up.frames = answerFrames("继续回答")
	h := newTestServer(t, up, 1, nil)

	body := `{"model":"qwen4-max","input":[
		{"type":"web_search_call","id":"ws_1","status":"completed","action":{"type":"search","query":"q"}},
		{"role":"user","content":"继续"}],"tools":[{"type":"web_search"}]}`
	rec := postResponses(t, h, body)
	if rec.Code != 200 {
		t.Fatalf("状态码 %d: %s", rec.Code, rec.Body.String())
	}
	submitted, _ := json.Marshal(up.gotSubmit)
	if strings.Contains(string(submitted), "web_search_call") {
		t.Fatalf("web_search_call 回放项不应进 prompt: %s", submitted)
	}
}

// TestResponsesBuiltinWebSearchStream 流式也要发 web_search_call 的 done
// 事件（magpie 的流式解析只认 output_item.done 里的 action.query）。
func TestResponsesBuiltinWebSearchStream(t *testing.T) {
	up := newFakeUpstream(t, 0)
	up.frames = answerFrames("答案见 https://example.com/s")
	h := newTestServer(t, up, 1, nil)

	body := `{"model":"qwen4-max","input":"Search the web for: qwen","stream":true,
		"tools":[{"type":"web_search"}]}`
	rec := postResponses(t, h, body)
	if rec.Code != 200 {
		t.Fatalf("状态码 %d: %s", rec.Code, rec.Body.String())
	}
	out := rec.Body.String()
	for _, want := range []string{`"type":"web_search_call"`, `"query":"qwen"`, `"sources"`, `https://example.com/s`} {
		if !strings.Contains(out, want) {
			t.Fatalf("流式响应缺 %q:\n%s", want, out)
		}
	}
}

func TestSearchQueryOf(t *testing.T) {
	cases := map[string]string{
		"Search the web for: github crca": "github crca",
		"  search the web for:  go 1.27 ": "go 1.27",
		"普通提问":                            "普通提问",
		"":                                "web search",
	}
	for in, want := range cases {
		if got := searchQueryOf(in); got != want {
			t.Errorf("searchQueryOf(%q) = %q, want %q", in, got, want)
		}
	}
}

func TestExtractSourceURLs(t *testing.T) {
	text := "来源：https://example.com/a，以及 [文档](https://example.com/b)。重复 https://example.com/a"
	got := extractSourceURLs(text)
	if len(got) != 2 || got[0] != "https://example.com/a" || got[1] != "https://example.com/b" {
		t.Fatalf("extractSourceURLs = %v", got)
	}
}
