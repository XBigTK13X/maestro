from __future__ import annotations

import codecs


class TerminalScreen:
    def __init__(self, rows: int = 60, cols: int = 150):
        self.rows = rows
        self.cols = cols
        self._grid: list[list[str]] = [[" "] * cols for _ in range(rows)]
        self.row = 0
        self.col = 0
        self._saved_cursor = (0, 0)
        self._wrap_pending = False
        self._state = "normal"
        self._csi_buf: list[str] = []
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="ignore")

    def reset(self) -> None:
        self._grid = [[" "] * self.cols for _ in range(self.rows)]
        self.row = 0
        self.col = 0
        self._saved_cursor = (0, 0)
        self._wrap_pending = False
        self._state = "normal"
        self._csi_buf.clear()

    def feed(self, data: bytes | str) -> None:
        text = self._decoder.decode(data, final=False) if isinstance(data, (bytes, bytearray)) else data
        for char in text:
            if self._state == "normal":
                self._handle_normal(char)
            elif self._state == "esc":
                self._handle_esc(char)
            elif self._state == "csi":
                self._handle_csi_char(char)
            elif self._state == "osc":
                if char == "\x07":
                    self._state = "normal"
                elif char == "\x1b":
                    self._state = "osc_esc"
            elif self._state == "osc_esc":
                self._state = "normal" if char == "\\" else "osc"
            elif self._state == "dcs":
                if char == "\x1b":
                    self._state = "dcs_esc"
            elif self._state == "dcs_esc":
                self._state = "normal" if char == "\\" else "dcs"
            elif self._state == "charset":
                self._state = "normal"

    def text(self) -> str:
        return "\n".join("".join(line).rstrip() for line in self._grid)

    def _line_feed(self) -> None:
        if self.row + 1 < self.rows:
            self.row += 1
        else:
            self._grid.pop(0)
            self._grid.append([" "] * self.cols)

    def _handle_normal(self, char: str) -> None:
        if char == "\x1b":
            self._state = "esc"
            return
        if char == "\r":
            self.col = 0
            self._wrap_pending = False
            return
        if char == "\n":
            self._line_feed()
            self._wrap_pending = False
            return
        if char == "\b":
            self.col = max(0, self.col - 1)
            self._wrap_pending = False
            return
        if char == "\t":
            self.col = min(self.cols - 1, (self.col // 8 + 1) * 8)
            self._wrap_pending = False
            return
        code_point = ord(char)
        if code_point < 0x20 or code_point == 0x7F:
            return
        if self._wrap_pending:
            self._line_feed()
            self.col = 0
            self._wrap_pending = False
        self._grid[self.row][self.col] = char
        if self.col + 1 < self.cols:
            self.col += 1
        else:
            self._wrap_pending = True

    def _handle_esc(self, char: str) -> None:
        if char == "[":
            self._csi_buf.clear()
            self._state = "csi"
            return
        if char == "]":
            self._state = "osc"
            return
        if char in ("P", "X", "^", "_"):
            self._state = "dcs"
            return
        if char in ("(", ")", "*", "+"):
            self._state = "charset"
            return
        if char == "c":
            self.reset()
            return
        if char == "7":
            self._saved_cursor = (self.row, self.col)
        elif char == "8":
            self.row, self.col = self._saved_cursor
            self._wrap_pending = False
        elif char == "D":
            self._line_feed()
            self._wrap_pending = False
        elif char == "M":
            if self.row > 0:
                self.row -= 1
            else:
                self._grid.pop()
                self._grid.insert(0, [" "] * self.cols)
            self._wrap_pending = False
        self._state = "normal"

    def _handle_csi_char(self, char: str) -> None:
        code_point = ord(char)
        if 0x20 <= code_point <= 0x3F:
            self._csi_buf.append(char)
            return
        if 0x40 <= code_point <= 0x7E:
            self._dispatch_csi(char, "".join(self._csi_buf))
        self._csi_buf.clear()
        self._state = "normal"

    def _parse_params(self, param_text: str) -> list[int]:
        if not param_text:
            return []
        values: list[int] = []
        for token in param_text.split(";"):
            digits = "".join(ch for ch in token if ch.isdigit())
            values.append(int(digits) if digits else 0)
        return values

    def _dispatch_csi(self, final_char: str, param_text: str) -> None:
        if param_text and param_text[0] in ("?", ">", "<", "="):
            return
        params = self._parse_params(param_text)
        first = params[0] if params else 0
        count = first if first > 0 else 1

        if final_char == "A":
            self.row = max(0, self.row - count)
            self._wrap_pending = False
        elif final_char == "B":
            self.row = min(self.rows - 1, self.row + count)
            self._wrap_pending = False
        elif final_char == "C":
            self.col = min(self.cols - 1, self.col + count)
            self._wrap_pending = False
        elif final_char == "D":
            self.col = max(0, self.col - count)
            self._wrap_pending = False
        elif final_char == "E":
            self.row = min(self.rows - 1, self.row + count)
            self.col = 0
            self._wrap_pending = False
        elif final_char == "F":
            self.row = max(0, self.row - count)
            self.col = 0
            self._wrap_pending = False
        elif final_char in ("G", "`"):
            self.col = max(0, min(self.cols - 1, count - 1))
            self._wrap_pending = False
        elif final_char == "d":
            self.row = max(0, min(self.rows - 1, count - 1))
            self._wrap_pending = False
        elif final_char in ("H", "f"):
            target_row = (params[0] if len(params) >= 1 and params[0] > 0 else 1) - 1
            target_col = (params[1] if len(params) >= 2 and params[1] > 0 else 1) - 1
            self.row = max(0, min(self.rows - 1, target_row))
            self.col = max(0, min(self.cols - 1, target_col))
            self._wrap_pending = False
        elif final_char == "K":
            self._erase_in_line(first)
        elif final_char == "J":
            self._erase_in_display(first)
        elif final_char == "X":
            end_col = min(self.cols, self.col + count)
            for col_idx in range(self.col, end_col):
                self._grid[self.row][col_idx] = " "
        elif final_char == "L":
            insert_count = min(count, self.rows - self.row)
            for _ in range(insert_count):
                self._grid.pop()
                self._grid.insert(self.row, [" "] * self.cols)
        elif final_char == "M":
            delete_count = min(count, self.rows - self.row)
            for _ in range(delete_count):
                self._grid.pop(self.row)
                self._grid.append([" "] * self.cols)
        elif final_char == "s":
            self._saved_cursor = (self.row, self.col)
        elif final_char == "u":
            self.row, self.col = self._saved_cursor
            self._wrap_pending = False

    def _erase_in_line(self, mode: int) -> None:
        line = self._grid[self.row]
        if mode == 0:
            for col_idx in range(self.col, self.cols):
                line[col_idx] = " "
        elif mode == 1:
            for col_idx in range(0, self.col + 1):
                line[col_idx] = " "
        elif mode == 2:
            for col_idx in range(self.cols):
                line[col_idx] = " "

    def _erase_in_display(self, mode: int) -> None:
        if mode == 0:
            self._erase_in_line(0)
            for row_idx in range(self.row + 1, self.rows):
                self._grid[row_idx] = [" "] * self.cols
        elif mode == 1:
            for row_idx in range(0, self.row):
                self._grid[row_idx] = [" "] * self.cols
            self._erase_in_line(1)
        elif mode in (2, 3):
            for row_idx in range(self.rows):
                self._grid[row_idx] = [" "] * self.cols
