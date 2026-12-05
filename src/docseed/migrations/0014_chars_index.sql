-- 2 文字以下の語のための全文検索（docs/design/search.md 4.3、data-model.md 3.5）
-- 日本語の文字を 1 文字ずつ空白で区切った本文（関数 ds_split_chars。charindex.py が db.connect で登録する）を
-- unicode61 で入れる。区切った本文を表の中に持つ（外部コンテンツにしない）ので、消すときに関数は要らない。
CREATE VIRTUAL TABLE chunks_chars USING fts5(
  text,
  tokenize = 'unicode61'
);

CREATE TRIGGER chunks_chars_ai AFTER INSERT ON chunks BEGIN
  INSERT INTO chunks_chars(rowid, text) VALUES (new.id, ds_split_chars(new.text));
END;
CREATE TRIGGER chunks_chars_ad AFTER DELETE ON chunks BEGIN
  DELETE FROM chunks_chars WHERE rowid = old.id;
END;
CREATE TRIGGER chunks_chars_au AFTER UPDATE OF text ON chunks BEGIN
  DELETE FROM chunks_chars WHERE rowid = old.id;
  INSERT INTO chunks_chars(rowid, text) VALUES (new.id, ds_split_chars(new.text));
END;

-- 今あるチャンクを入れる（チャンク 10 万件で数十秒）
INSERT INTO chunks_chars(rowid, text) SELECT id, ds_split_chars(text) FROM chunks;
