package session

import (
	"bytes"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"

	"mineru-tools/internal/config"
)

// 这里只验证真实序列化后的字节稳定性，不把它等同于网关缓存命中。
func TestStageBPromptPrefixThroughHTTP(t *testing.T) {
	for _, protocol := range []string{"openai", "anthropic", "responses"} {
		t.Run(protocol, func(t *testing.T) {
			bodies := make(chan []byte, 2)
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				body, err := io.ReadAll(r.Body)
				if err != nil {
					http.Error(w, err.Error(), http.StatusBadRequest)
					return
				}
				bodies <- body
				w.WriteHeader(http.StatusNoContent)
			}))
			defer server.Close()
			c := &Client{model: "stage-b-local", requestBody: map[string]any{
				"trace_integer": json.Number("9007199254740993"),
				"nested":        map[string]any{"integer": json.Number("18446744073709551615")},
			}, reasoningEffort: "high"}
			build := c.buildBody
			budgetKey := "max_tokens"
			if protocol == "anthropic" {
				build = c.buildAnthropicBody
			} else if protocol == "responses" {
				build = c.buildResponsesBody
				budgetKey = "max_output_tokens"
			}
			prompt := strings.Repeat("fixed-prompt-前缀\n", 4096)
			for _, budget := range []int{4096, 8192} {
				req := &ChatRequest{Model: c.model, MaxTokens: budget,
					Messages: []ChatMessage{{Role: "system", Content: prompt}, {Role: "user", Content: "固定问题"}},
					Tools: []map[string]any{{"type": "function", "function": map[string]any{
						"name": "local_only", "description": "不执行的本地测试工具", "parameters": map[string]any{"type": "object"},
					}}},
				}
				raw, err := build(req)
				if err != nil {
					t.Fatal(err)
				}
				response, err := server.Client().Post(server.URL, "application/json", bytes.NewReader(raw))
				if err != nil {
					t.Fatal(err)
				}
				response.Body.Close()
				if response.StatusCode != http.StatusNoContent {
					t.Fatalf("本地接收失败：%s", response.Status)
				}
			}
			first, second := <-bodies, <-bodies
			marker := []byte(`,"` + budgetKey + `":`)
			a, b := bytes.Index(first, marker), bytes.Index(second, marker)
			if a < len(prompt) || b != a || !bytes.Equal(first[:a], second[:b]) {
				t.Fatalf("长提示词前缀不稳定：首个预算字段位置 %d/%d", a, b)
			}
			if bytes.Equal(first, second) {
				t.Fatal("预算变化未反映到最终请求")
			}
			for _, raw := range [][]byte{first, second} {
				var body map[string]json.RawMessage
				if err := json.Unmarshal(raw, &body); err != nil {
					t.Fatal(err)
				}
				var nested map[string]json.RawMessage
				if err := json.Unmarshal(body["nested"], &nested); err != nil {
					t.Fatal(err)
				}
				if string(body["trace_integer"]) != "9007199254740993" || string(nested["integer"]) != "18446744073709551615" {
					t.Fatal("多轮请求注入损失大整数精度")
				}
			}
		})
	}
}

func TestStageBDefaultProtocolPrefixes(t *testing.T) {
	// No request_body, thinking or effort: exercise the previously bypassed path.
	client := &Client{model: "stage-b-local"}
	for _, tc := range []struct {
		name, budgetKey string
		build           func(*ChatRequest) ([]byte, error)
	}{
		{"openai", "max_tokens", client.buildBody},
		{"anthropic", "max_tokens", client.buildAnthropicBody},
		{"responses", "max_output_tokens", client.buildResponsesBody},
	} {
		t.Run(tc.name, func(t *testing.T) {
			prompt := strings.Repeat("fixed-default-prompt-", 4096)
			payload := &ChatRequest{Model: client.model, MaxTokens: 4096,
				Messages: []ChatMessage{{Role: "system", Content: prompt}, {Role: "user", Content: "local-only"}}}
			a, err := tc.build(payload)
			if err != nil {
				t.Fatal(err)
			}
			payload.MaxTokens = 8192
			b, err := tc.build(payload)
			if err != nil {
				t.Fatal(err)
			}
			marker := []byte(`,"` + tc.budgetKey + `":`)
			i, j := bytes.Index(a, marker), bytes.Index(b, marker)
			if i < len(prompt) || i != j || !bytes.Equal(a[:i], b[:j]) || bytes.Equal(a, b) {
				t.Fatalf("default %s prefix not stable: budget offsets=%d/%d", tc.name, i, j)
			}
		})
	}
}

func TestStageBInjectionPreservesExactNumbers(t *testing.T) {
	raw := []byte(`{"model":"local","messages":[],"n":9007199254740993,"nested":{"n":18446744073709551615},"output_config":{"format":{"n":9007199254740993}}}`)
	injected, err := injectRequestBody(raw, map[string]any{"max_tokens": 4096})
	if err != nil {
		t.Fatal(err)
	}
	result, err := withOutputEffort(injected, "high")
	if err != nil {
		t.Fatal(err)
	}
	for _, literal := range []string{`"n":9007199254740993`, `"n":18446744073709551615`, `"format":{"n":9007199254740993}`, `"effort":"high"`} {
		if !bytes.Contains(result, []byte(literal)) {
			t.Fatalf("丢失精确字段 %s：%s", literal, result)
		}
	}
	for _, invalid := range []string{`{`, `[]`, `"not-object"`, `{} {}`, `{} trailing`, `{} null`} {
		if _, err := injectRequestBody([]byte(invalid), nil); err == nil {
			t.Errorf("非法对象应被拒绝：%s", invalid)
		}
		if _, err := withOutputEffort([]byte(invalid), "high"); err == nil {
			t.Errorf("effort 非法对象应被拒绝：%s", invalid)
		}
	}
}

func TestStageBOutputBudgetBoundaries(t *testing.T) {
	for _, tc := range []struct {
		name                     string
		max, limit, prompt, want int
	}{
		{"未设输出上限", 0, 262144, 100000, 0},
		{"未设上下文上限", 8192, 0, 100000, 8192},
		{"完整预算可用", 8192, 32768, 10000, 8192},
		{"恰好可用", 8192, 32768, 23552, 8192},
		{"截断到4096", 8192, 32768, 23553, 4096},
		{"桶边界4096", 8192, 32768, 27648, 4096},
		{"小于4096不量化", 8192, 32768, 27649, 4095},
		{"恰好512", 8192, 32768, 31232, 512},
		{"保留既有512下限", 8192, 32768, 32768, 512},
		{"配置小于下限仍优先", 128, 32768, 32768, 128},
		{"真实大窗口截断", 131072, 262144, 131074, 122880},
	} {
		t.Run(tc.name, func(t *testing.T) {
			if got := sessionOutputBudget(tc.max, tc.limit, tc.prompt); got != tc.want {
				t.Fatalf("预算=%d，期望=%d", got, tc.want)
			}
		})
	}
	previous := 131072
	for prompt := 0; prompt <= 270000; prompt += 37 {
		got := sessionOutputBudget(131072, 262144, prompt)
		if got < 512 || got > previous {
			t.Fatalf("输入增长时预算不应上升或低于下限：prompt=%d budget=%d previous=%d", prompt, got, previous)
		}
		available := 262144 - prompt - 5242
		if available >= 512 && got > available {
			t.Fatalf("量化预算超出实际余量：%d > %d", got, available)
		}
		previous = got
	}
}

type stageBSlowTool struct {
	pause bool
	run   func(string) (ToolResult, error)
}

func (t *stageBSlowTool) Name() string                            { return "stage_b_slow" }
func (t *stageBSlowTool) Definition() map[string]any              { return map[string]any{"type": "function"} }
func (t *stageBSlowTool) PauseSlotDuringExec() bool               { return t.pause }
func (t *stageBSlowTool) Execute(args string) (ToolResult, error) { return t.run(args) }

func TestStageBExecuteToolPausesAndRestoresSlot(t *testing.T) {
	for _, mode := range []string{"success", "error", "panic"} {
		t.Run(mode, func(t *testing.T) {
			model := "stage-b-" + mode
			SetModelConcurrency(map[string]int{model: 1})
			defer SetModelConcurrency(nil)
			entered, finishTool, peerAcquired, finishPeer := make(chan struct{}), make(chan struct{}), make(chan struct{}), make(chan struct{})
			var toolOnce, peerOnce sync.Once
			type outcome struct {
				result     ToolResult
				panicValue any
			}
			done := make(chan outcome, 1)
			peerDone := make(chan struct{})
			tool := &stageBSlowTool{pause: true, run: func(args string) (ToolResult, error) {
				close(entered)
				<-finishTool
				if mode == "error" {
					return ToolResult{}, errors.New("stage-b-tool-error")
				}
				if mode == "panic" {
					panic("stage-b-tool-panic")
				}
				return ToolResult{Text: args}, nil
			}}
			s := &Session{modelCfg: config.ModelConfig{Model: model}, tools: []Tool{tool}}
			s.holdModelSlot(acquireModelSlot(model))
			peer := &Session{modelCfg: config.ModelConfig{Model: model}}
			go func() {
				peer.holdModelSlot(acquireModelSlot(model))
				close(peerAcquired)
				<-finishPeer
				peer.releaseModelSlot()
				close(peerDone)
			}()
			var call ToolCall
			call.Function.Name, call.Function.Arguments = tool.Name(), "正常结果"
			go func() {
				var out outcome
				defer func() { out.panicValue = recover(); done <- out }()
				out.result = s.executeTool(call)
			}()
			completed := false
			defer func() {
				toolOnce.Do(func() { close(finishTool) })
				peerOnce.Do(func() { close(finishPeer) })
				// 失败路径也放开父槽，避免本测试制造孤儿等待者。
				s.releaseModelSlot()
				if !completed {
					select {
					case <-done:
					case <-time.After(2 * time.Second):
						t.Error("工具清理超时")
					}
				}
				s.releaseModelSlot()
				select {
				case <-peerDone:
				case <-time.After(2 * time.Second):
					t.Error("同级会话清理超时")
				}
			}()
			select {
			case <-entered:
			case <-time.After(2 * time.Second):
				t.Fatal("未进入真实工具执行")
			}
			select {
			case <-peerAcquired:
			case <-time.After(2 * time.Second):
				t.Fatal("慢工具阻塞期间其他session未获得槽位")
			}
			select {
			case <-done:
				t.Fatal("慢工具不应提前返回")
			default:
			}
			toolOnce.Do(func() { close(finishTool) })
			select {
			case <-done:
				t.Fatal("同级会话仍持槽时父session不应完成恢复")
			case <-time.After(30 * time.Millisecond):
			}
			peerOnce.Do(func() { close(finishPeer) })
			var out outcome
			select {
			case out = <-done:
				completed = true
			case <-time.After(2 * time.Second):
				t.Fatal("工具结束后未恢复模型槽位")
			}
			if mode == "success" && (out.result.Text != "正常结果" || out.panicValue != nil) {
				t.Fatalf("正常结果异常：%+v", out)
			}
			if mode == "error" && (out.result.Text != "TOOL ERROR: stage-b-tool-error" || out.panicValue != nil) {
				t.Fatalf("错误结果异常：%+v", out)
			}
			if mode == "panic" && out.panicValue != "stage-b-tool-panic" {
				t.Fatalf("panic传播异常：%+v", out)
			}
			s.slotMu.Lock()
			restored := s.slotRelease != nil
			s.slotMu.Unlock()
			modelSlotMu.Lock()
			occupied := len(modelSlots[model])
			modelSlotMu.Unlock()
			if !restored || occupied != 1 || s.ToolInvoked != 1 {
				t.Fatalf("恢复后槽状态错误：restored=%v occupied=%d invoked=%d", restored, occupied, s.ToolInvoked)
			}
			s.releaseModelSlot()
			modelSlotMu.Lock()
			remaining := len(modelSlots[model])
			modelSlotMu.Unlock()
			if remaining != 0 {
				t.Fatalf("父session释放后槽泄露：%d", remaining)
			}
			// 再次实际获取并释放，防止只检查session字段掩盖闸门泄露。
			release := acquireModelSlot(model)
			release()
		})
	}
}

func TestStageBExecuteToolOptOutKeepsSlot(t *testing.T) {
	const model = "stage-b-opt-out"
	SetModelConcurrency(map[string]int{model: 1})
	defer SetModelConcurrency(nil)
	s := &Session{modelCfg: config.ModelConfig{Model: model}}
	s.holdModelSlot(acquireModelSlot(model))
	defer s.releaseModelSlot()
	s.tools = []Tool{&stageBSlowTool{run: func(string) (ToolResult, error) {
		modelSlotMu.Lock()
		occupied := len(modelSlots[model])
		modelSlotMu.Unlock()
		if occupied != 1 {
			t.Errorf("未选择暂停的工具不应释放槽位：%d", occupied)
		}
		return ToolResult{Text: "未暂停"}, nil
	}}}
	var call ToolCall
	call.Function.Name = "stage_b_slow"
	if got := s.executeTool(call); got.Text != "未暂停" {
		t.Fatal(got.Text)
	}
}
