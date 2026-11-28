package session

import (
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

// 压缩是 append-only 的：note 写在磁盘末尾，而压缩刻意保留的「原始任务 +
// 最近 8 条」在时间上排在 note **之前**。回放时从 note 起截断就会把这两
// 部分一起丢掉（恢复出来的会话既没有任务、也没有最近上下文）。压缩现在
// 在写完 note 后再把这两部分补写一遍，磁盘回放因此等于内存里的状态。
func TestLoadTranscriptReplaysCompactionKeepTail(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "s.jsonl")

	head := []ChatMessage{{Role: "system", Content: "SYS"}, {Role: "user", Content: "原始任务"}}
	tail := []ChatMessage{
		{Role: "assistant", Content: "最近一轮 A"},
		{Role: "tool", Content: "最近一轮 B", ToolCallID: "c1"},
	}
	note := ChatMessage{Role: "user", Content: "=== COMPRESSED SESSION CONTEXT (auto-generated; the earlier turns were summarised) ===\n摘要正文"}

	// 反面：只有 note（修复前的磁盘形态）→ 任务与 tail 全丢
	w, err := NewTranscript(path)
	if err != nil {
		t.Fatal(err)
	}
	for _, m := range append(append(append([]ChatMessage{}, head...), ChatMessage{Role: "assistant", Content: "被压掉的中间段"}), tail...) {
		if err := w.Append(m); err != nil {
			t.Fatal(err)
		}
	}
	if err := w.Append(note); err != nil {
		t.Fatal(err)
	}
	_ = w.Close()
	got, err := LoadTranscript(path)
	if err != nil {
		t.Fatal(err)
	}
	if len(got) != 1 {
		t.Fatalf("修复前形态应只剩 note，实际 %d 条", len(got))
	}

	// 正面：note 之后补写「原始任务 + tail」→ 回放包含两者
	w2, err := NewTranscript(path)
	if err != nil {
		t.Fatal(err)
	}
	for _, m := range head[1:] {
		if err := w2.Append(m); err != nil {
			t.Fatal(err)
		}
	}
	for _, m := range tail {
		if err := w2.Append(m); err != nil {
			t.Fatal(err)
		}
	}
	_ = w2.Close()
	got, err = LoadTranscript(path)
	if err != nil {
		t.Fatal(err)
	}
	var texts []string
	for _, m := range got {
		texts = append(texts, ContentString(m))
	}
	joined := strings.Join(texts, "|")
	for _, want := range []string{"摘要正文", "原始任务", "最近一轮 A", "最近一轮 B"} {
		if !strings.Contains(joined, want) {
			t.Errorf("回放缺少 %q：%s", want, joined)
		}
	}
	if strings.Contains(joined, "被压掉的中间段") {
		t.Errorf("被压缩的中间段不应复活：%s", joined)
	}
	if strings.Contains(joined, "SYS") {
		t.Errorf("system 提示词不应进入回放（由 SetMessages 重新插入）：%s", joined)
	}
}

// 元信息行（t=meta）记录"这次运行模型被交代了什么"：系统提示词 + 工具定义。
// 它**不参与回放**（LoadTranscript 只认 t=="msg"），因此续跑语义不变；
// 同一份系统提示词重复挂载时不会写第二条。
func TestRewriteTranscriptReopensWriterAfterRename(t *testing.T) {
	path := filepath.Join(t.TempDir(), "s.jsonl")
	w, err := NewTranscript(path)
	if err != nil {
		t.Fatal(err)
	}
	defer w.Close()
	sess := &Session{transcript: w}
	if err := w.Append(ChatMessage{Role: "user", Content: "before"}); err != nil {
		t.Fatal(err)
	}

	err = sess.RewriteTranscript(path, func() error {
		tmp := path + ".tmp"
		if err := os.WriteFile(tmp, []byte("{\"t\":\"msg\",\"role\":\"user\",\"text\":\"kept\"}\n"), 0o644); err != nil {
			return err
		}
		return os.Rename(tmp, path)
	})
	if err != nil {
		t.Fatal(err)
	}
	if got := w.Lines(); got != 1 {
		t.Fatalf("writer 行数 = %d，期望 1", got)
	}
	if err := w.Append(ChatMessage{Role: "user", Content: "queued"}); err != nil {
		t.Fatalf("截断替换后追加失败: %v", err)
	}
	data, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	if got := string(data); !strings.Contains(got, `"text":"kept"`) || !strings.Contains(got, `"text":"queued"`) || strings.Contains(got, "before") {
		t.Fatalf("应只在替换后的文件追加 queued 行，实际内容：%s", got)
	}
	if got := w.Lines(); got != 2 {
		t.Fatalf("追加后 writer 行数 = %d，期望 2", got)
	}
}

func TestRewriteTranscriptReopensWriterAfterCallbackError(t *testing.T) {
	path := filepath.Join(t.TempDir(), "s.jsonl")
	w, err := NewTranscript(path)
	if err != nil {
		t.Fatal(err)
	}
	defer w.Close()
	sess := &Session{transcript: w}
	wantErr := fmt.Errorf("rewrite failed")
	err = sess.RewriteTranscript(path, func() error { return wantErr })
	if !errors.Is(err, wantErr) {
		t.Fatalf("RewriteTranscript error = %v，期望包含 %v", err, wantErr)
	}
	if err := w.Append(ChatMessage{Role: "user", Content: "after error"}); err != nil {
		t.Fatalf("callback 失败后 writer 未重开: %v", err)
	}
	if got := w.Lines(); got != 1 {
		t.Fatalf("callback 失败后 writer 行数 = %d，期望 1", got)
	}
}

func TestRewriteTranscriptRejectsMismatchedPath(t *testing.T) {
	path := filepath.Join(t.TempDir(), "s.jsonl")
	other := filepath.Join(t.TempDir(), "other.jsonl")
	w, err := NewTranscript(path)
	if err != nil {
		t.Fatal(err)
	}
	defer w.Close()
	sess := &Session{transcript: w}
	called := false
	if err := sess.RewriteTranscript(other, func() error {
		called = true
		return os.WriteFile(other, []byte("touched"), 0o644)
	}); err == nil {
		t.Fatal("路径不匹配时应返回错误")
	}
	if called {
		t.Fatal("路径不匹配时不应调用 rewrite")
	}
	if _, err := os.Stat(other); !os.IsNotExist(err) {
		t.Fatalf("路径错误时不得触碰目标文件，stat error = %v", err)
	}
}

func TestSessionRewriteTranscriptRejectsMissingWriter(t *testing.T) {
	for name, sess := range map[string]*Session{"nil session": nil, "nil writer": {}} {
		t.Run(name, func(t *testing.T) {
			called := false
			err := sess.RewriteTranscript(filepath.Join(t.TempDir(), "s.jsonl"), func() error {
				called = true
				return nil
			})
			if err == nil || !strings.Contains(err.Error(), "no transcript writer") || called {
				t.Fatalf("missing writer must reject rewrite without calling callback: err=%v called=%v", err, called)
			}
		})
	}
}

func TestRewriteTranscriptRejectsClosedWriter(t *testing.T) {
	path := filepath.Join(t.TempDir(), "s.jsonl")
	w, err := NewTranscript(path)
	if err != nil {
		t.Fatal(err)
	}
	if err := w.Append(ChatMessage{Role: "user", Content: "untouched"}); err != nil {
		t.Fatal(err)
	}
	if err := w.Close(); err != nil {
		t.Fatal(err)
	}
	before, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	called := false
	err = w.RewriteTranscript(path, func() error { called = true; return nil })
	if err == nil || !strings.Contains(err.Error(), "writer is closed") || called || w.file != nil {
		t.Fatalf("closed writer must stay closed and reject callback: err=%v called=%v file=%v", err, called, w.file)
	}
	after, err := os.ReadFile(path)
	if err != nil || string(after) != string(before) {
		t.Fatalf("rejected rewrite changed transcript: err=%v before=%s after=%s", err, before, after)
	}
}

func TestRewriteTranscriptRefreshesLinesAndMetaHash(t *testing.T) {
	path := filepath.Join(t.TempDir(), "s.jsonl")
	w, err := NewTranscript(path)
	if err != nil {
		t.Fatal(err)
	}
	defer w.Close()
	meta := func(prompt string) {
		t.Helper()
		if err := w.AppendMeta("system", "convert", "offline-model", prompt, nil); err != nil {
			t.Fatal(err)
		}
	}
	meta("kept prompt")
	keptHash := w.lastMetaHash
	kept, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	meta("discarded prompt")
	discardedHash := w.lastMetaHash
	if keptHash == "" || discardedHash == keptHash {
		t.Fatal("fixture must contain distinct metadata hashes")
	}
	if err := w.Append(ChatMessage{Role: "user", Content: "discarded message"}); err != nil {
		t.Fatal(err)
	}
	if w.Lines() != 3 {
		t.Fatalf("fixture line count = %d, want 3", w.Lines())
	}
	if err := w.RewriteTranscript(path, func() error { return os.WriteFile(path, kept, 0o644) }); err != nil {
		t.Fatal(err)
	}
	if w.Lines() != 1 || w.lastMetaHash != keptHash {
		t.Fatalf("rewrite did not refresh metadata: lines=%d hash=%q want=%q", w.Lines(), w.lastMetaHash, keptHash)
	}
	meta("kept prompt")
	if w.Lines() != 1 {
		t.Fatalf("retained prompt should deduplicate, lines=%d", w.Lines())
	}
	meta("discarded prompt")
	meta("discarded prompt")
	if w.Lines() != 2 || w.lastMetaHash != discardedHash {
		t.Fatalf("removed prompt should append exactly once: lines=%d hash=%q", w.Lines(), w.lastMetaHash)
	}
	data, err := os.ReadFile(path)
	if err != nil || strings.Count(string(data), "\n") != 2 || strings.Count(string(data), `"t":"meta"`) != 2 {
		t.Fatalf("disk metadata differs from writer: err=%v data=%s", err, data)
	}
	if err := w.RewriteTranscript(path, func() error { return os.WriteFile(path, []byte{}, 0o644) }); err != nil {
		t.Fatal(err)
	}
	if w.Lines() != 0 || w.lastMetaHash != "" {
		t.Fatalf("removing all metadata must reset the cache: lines=%d hash=%q", w.Lines(), w.lastMetaHash)
	}
	meta("discarded prompt")
	data, err = os.ReadFile(path)
	if err != nil || w.Lines() != 1 || strings.Count(string(data), `"t":"meta"`) != 1 {
		t.Fatalf("prompt must append again after removing all metadata: err=%v lines=%d data=%s", err, w.Lines(), data)
	}
}

func TestRewriteTranscriptReopenFailureJoinsErrors(t *testing.T) {
	for _, callbackFails := range []bool{false, true} {
		t.Run(fmt.Sprintf("callback_error=%v", callbackFails), func(t *testing.T) {
			path := filepath.Join(t.TempDir(), "s.jsonl")
			w, err := NewTranscript(path)
			if err != nil {
				t.Fatal(err)
			}
			t.Cleanup(func() { _ = w.Close() })
			callbackErr := errors.New("rewrite callback failed after replacing path")
			err = w.RewriteTranscript(path, func() error {
				if err := os.Remove(path); err != nil {
					t.Fatal(err)
				}
				if err := os.Mkdir(path, 0o755); err != nil {
					t.Fatal(err)
				}
				if callbackFails {
					return callbackErr
				}
				return nil
			})
			var openErr *os.PathError
			if err == nil || !strings.Contains(err.Error(), "reopen transcript") || !errors.As(err, &openErr) || openErr.Path != path {
				t.Fatalf("expected wrapped reopen path error: %v", err)
			}
			if _, joined := err.(interface{ Unwrap() []error }); !joined || errors.Is(err, callbackErr) != callbackFails {
				t.Fatalf("joined error must preserve callback and reopen failures: %v", err)
			}
			if w.file != nil {
				t.Fatal("failed reopen must leave the writer file nil")
			}
			called := false
			if err := w.RewriteTranscript(path, func() error { called = true; return nil }); err == nil || called {
				t.Fatalf("failed reopen must leave a cleanly closed writer: err=%v called=%v", err, called)
			}
			if err := w.Close(); err != nil {
				t.Fatalf("Close after failed reopen must be safe: %v", err)
			}
			if err := os.Remove(path); err != nil {
				t.Fatalf("remove replacement directory: %v", err)
			}
		})
	}
}

func TestTranscriptMetaLine(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "s.jsonl")
	w, err := NewTranscript(path)
	if err != nil {
		t.Fatal(err)
	}
	tools := []ToolSnapshot{{Name: "read_file", Description: "读文件", Parameters: json.RawMessage(`{"type":"object"}`)}}
	if err := w.AppendMeta("system", "style", "glm-4.6", "你是样式助手", tools); err != nil {
		t.Fatal(err)
	}
	if err := w.AppendMeta("system", "style", "glm-4.6", "你是样式助手", tools); err != nil {
		t.Fatal(err) // 同一提示词：应被去重
	}
	if err := w.Append(ChatMessage{Role: "user", Content: "开始"}); err != nil {
		t.Fatal(err)
	}
	_ = w.Close()

	body, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	if n := strings.Count(string(body), `"t":"meta"`); n != 1 {
		t.Fatalf("meta 行应只写一条（去重），实际 %d 条:\n%s", n, body)
	}
	if !strings.Contains(string(body), `"system_sha"`) || !strings.Contains(string(body), "read_file") {
		t.Fatalf("meta 行缺少系统提示词哈希或工具定义:\n%s", body)
	}

	// 回放必须只看到消息
	msgs, err := LoadTranscript(path)
	if err != nil {
		t.Fatal(err)
	}
	if len(msgs) != 1 || msgs[0].Role != "user" {
		t.Fatalf("回放应只有 1 条 user 消息，实际 %d 条: %+v", len(msgs), msgs)
	}

	// 换了系统提示词（新一次运行）→ 再写一条
	w2, err := NewTranscript(path)
	if err != nil {
		t.Fatal(err)
	}
	if err := w2.AppendMeta("system", "style", "glm-4.6", "你是样式助手（新）", tools); err != nil {
		t.Fatal(err)
	}
	_ = w2.Close()
	body, _ = os.ReadFile(path)
	if n := strings.Count(string(body), `"t":"meta"`); n != 2 {
		t.Fatalf("提示词变化后应追加一条，实际 %d 条", n)
	}
	if msgs, _ = LoadTranscript(path); len(msgs) != 1 {
		t.Fatalf("新增 meta 行后回放仍应只有 1 条消息，实际 %d", len(msgs))
	}
}

// P7: partial sidecar —— WritePartial 原子覆写、ClearPartial 清干净、
// Close 顺手清（会话中途消失也不能留下过期快照）。
func TestPartialSidecar(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "s.jsonl")
	w, err := NewTranscript(path)
	if err != nil {
		t.Fatal(err)
	}
	if err := w.WritePartial(PartialRecord{Phase: "reasoning", Text: "思考中…", Ts: 123}); err != nil {
		t.Fatal(err)
	}
	data, err := os.ReadFile(path + ".partial")
	if err != nil {
		t.Fatal(err)
	}
	var p PartialRecord
	if err := json.Unmarshal(data, &p); err != nil {
		t.Fatal(err)
	}
	if p.Phase != "reasoning" || p.Text != "思考中…" {
		t.Fatalf("unexpected partial: %+v", p)
	}
	// 覆写：tmp 文件不能残留
	if err := w.WritePartial(PartialRecord{Phase: "content", Text: "输出中", Ts: 456}); err != nil {
		t.Fatal(err)
	}
	if _, err := os.Stat(path + ".partial.tmp"); !os.IsNotExist(err) {
		t.Fatalf("tmp file left behind: %v", err)
	}
	// Append 一条消息后 sidecar 应被清（真实流程经 appendTranscript，这里直接验证语义）
	if err := w.Append(ChatMessage{Role: "assistant", Content: "done"}); err != nil {
		t.Fatal(err)
	}
	w.ClearPartial()
	if _, err := os.Stat(path + ".partial"); !os.IsNotExist(err) {
		t.Fatalf("partial not cleared: %v", err)
	}
	// Close 也要清：再写一个然后 Close
	if err := w.WritePartial(PartialRecord{Phase: "content", Text: "x", Ts: 1}); err != nil {
		t.Fatal(err)
	}
	if err := w.Close(); err != nil {
		t.Fatal(err)
	}
	if _, err := os.Stat(path + ".partial"); !os.IsNotExist(err) {
		t.Fatalf("partial survived Close: %v", err)
	}
}

// T21：检查点注释 = DSH 式——首行 marker（续跑折叠靠 HasPrefix 认它）+
// <compacted-summary> 说明与 XML 包裹 + <summary> 内嵌摘要。
func TestCheckpointNote(t *testing.T) {
	note := checkpointNote("摘要正文")
	if !strings.HasPrefix(note, "=== COMPRESSED SESSION CONTEXT") {
		t.Fatalf("note 必须以 marker 开头（续跑折叠依赖）: %q", note[:60])
	}
	for _, want := range []string{"<compacted-summary>", "</compacted-summary>", "<summary>", "</summary>", "摘要正文", "without restating it"} {
		if !strings.Contains(note, want) {
			t.Fatalf("note 缺少 %q", want)
		}
	}
	// LoadTranscript 的折叠判定兼容新旧两种形态
	if !strings.HasPrefix(note, compactedMarker) || !strings.HasPrefix("=== COMPRESSED SESSION CONTEXT (auto-generated; the earlier turns were summarised) ===\n旧", compactedMarker) {
		t.Fatal("marker 前缀判定应同时兼容新旧 note")
	}
}

// T56：multipart 内容经 json 往返后是 []interface{}——必须拆出文本并把
// image_url 存成媒体文件，而不是整体序列化成 JSON 字符串落盘。
func TestAppendMultipartAfterJSONRoundTrip(t *testing.T) {
	dir := t.TempDir()
	tr, err := NewTranscript(filepath.Join(dir, "s.jsonl"))
	if err != nil {
		t.Fatal(err)
	}
	// 模拟 img2text recorder 的 json.Marshal/Unmarshal 往返结果
	content := []interface{}{
		map[string]interface{}{"type": "text", "text": "描述这张图"},
		map[string]interface{}{"type": "image_url", "image_url": map[string]interface{}{
			"url": "data:image/jpeg;base64,/9j/4AAQSkZJRg=="}},
	}
	if err := tr.Append(ChatMessage{Role: "user", Content: content}); err != nil {
		t.Fatal(err)
	}
	tr.Close()
	data, _ := os.ReadFile(filepath.Join(dir, "s.jsonl"))
	line := string(data)
	if strings.Contains(line, `"image_url"`) {
		t.Errorf("multipart array leaked as raw JSON: %.200s", line)
	}
	if !strings.Contains(line, "描述这张图") {
		t.Errorf("text part missing: %.200s", line)
	}
	if !strings.Contains(line, "file://media/") {
		t.Errorf("image not stored as media ref: %.200s", line)
	}
}

// 回归钉（2026-09-20）：latex view_image/view_pdf 视觉回传的 user 行必须落
// images——T56 重构把断言从 map[string]string 换成 map[string]interface{}，
// 静默丢图一整类（存量老转录有图、新转录无图）。两种 map 形态都要认。
func TestAppendToolImageTurnStoresImage(t *testing.T) {
	for name, content := range map[string]any{
		"string-map（toolImageContent 形态）": []map[string]interface{}{
			{"type": "text", "text": "Tool image output from view_image (call call_X) (for your visual review):"},
			{"type": "image_url", "image_url": map[string]string{"url": "data:image/png;base64,aGVsbG8="}},
		},
		"any-map（JSON 往返形态）": []map[string]interface{}{
			{"type": "text", "text": "Tool image output from view_image (call call_X) (for your visual review):"},
			{"type": "image_url", "image_url": map[string]interface{}{"url": "data:image/png;base64,aGVsbG8="}},
		},
	} {
		t.Run(name, func(t *testing.T) {
			p := t.TempDir() + "/t.jsonl"
			w, err := NewTranscript(p)
			if err != nil {
				t.Fatal(err)
			}
			if err := w.Append(ChatMessage{Role: "user", Content: content}); err != nil {
				t.Fatal(err)
			}
			w.Close()
			raw, _ := os.ReadFile(p)
			if !strings.Contains(string(raw), `"images":["file://media/`) {
				t.Fatalf("images 丢失:\n%s", raw)
			}
		})
	}
}
