-- Exact-position translation over a conversion-time position map.
--
-- The Python helper emits <cache-id>.positions.sqlite next to the EPUB.
-- Each translation uses a short-lived read-only SQLite connection.

local PositionMap = {}

local XPOINTER_RE = "^(/.*)%.(%d+)$"
local STEP_RE = "^([^%[]+)%[(%d+)%]$"

local function canonical_step(step)
    local name, index = step:match(STEP_RE)
    if not name then
        return step
    end
    if tonumber(index) == 1 then
        return name
    end
    return step
end

function PositionMap.sidecar_path(epub_path)
    local stem = epub_path:gsub("%.epub$", "")
    return stem .. ".positions.sqlite"
end

local function query_one(db, sql, ...)
    local statement = db:prepare(sql)
    local row = statement:bind(...):step()
    statement:close()
    if row then
        return unpack(row)
    end
end

local function with_map(epub_path, translate, position)
    local db
    local ok, result, err = pcall(function()
        local sqlite = require("lua-ljsqlite3/init")
        db = assert(sqlite.open(PositionMap.sidecar_path(epub_path), "ro"))
        local version, max_pid, fragment_count = query_one(db, "SELECT version, max_pid, fragment_count FROM metadata LIMIT 1")
        max_pid = tonumber(max_pid)
        fragment_count = tonumber(fragment_count)
        if tonumber(version) ~= 1 or not max_pid or max_pid <= 0 or not fragment_count or fragment_count <= 0 then
            return nil, "invalid position map for " .. epub_path
        end
        return translate(db, max_pid, fragment_count, position)
    end)
    if db then
        pcall(db.close, db)
    end
    if not ok then
        return nil, "position map query failed: " .. tostring(result)
    end
    return result, err
end

local function encode_long(eid, offset)
    -- Mirrors Python: b64(0x01 + eid_le32 + offset_le32).
    local raw = string.char(
        1,
        eid % 256,
        math.floor(eid / 256) % 256,
        math.floor(eid / 65536) % 256,
        math.floor(eid / 16777216) % 256,
        offset % 256,
        math.floor(offset / 256) % 256,
        math.floor(offset / 65536) % 256,
        math.floor(offset / 16777216) % 256
    )
    local mime = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"
    return (
        raw:gsub("...", function(chunk)
            local b1, b2, b3 = chunk:byte(1, 3)
            local n = b1 * 65536 + b2 * 256 + b3
            return table.concat({
                mime:sub(math.floor(n / 262144) % 64 + 1, math.floor(n / 262144) % 64 + 1),
                mime:sub(math.floor(n / 4096) % 64 + 1, math.floor(n / 4096) % 64 + 1),
                mime:sub(math.floor(n / 64) % 64 + 1, math.floor(n / 64) % 64 + 1),
                mime:sub(n % 64 + 1, n % 64 + 1),
            })
        end)
    )
end

function PositionMap.decode_long(long_position)
    if type(long_position) ~= "string" then
        return nil, "invalid native long position"
    end
    local raw = {}
    local mime = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"
    long_position = long_position:gsub("=+$", "")
    if #long_position ~= 12 then
        return nil, "unsupported native long position"
    end
    for ch in long_position:gmatch(".") do
        local v = mime:find(ch, 1, true)
        if not v then
            return nil, "invalid native long position"
        end
        table.insert(raw, v - 1)
    end
    local bits = {}
    for _, v in ipairs(raw) do
        for i = 5, 0, -1 do
            table.insert(bits, math.floor(v / 2 ^ i) % 2)
        end
    end
    local bytes = {}
    for i = 0, math.floor(#bits / 8) - 1 do
        local b = 0
        for j = 1, 8 do
            b = b * 2 + bits[i * 8 + j]
        end
        table.insert(bytes, b)
    end
    if #bytes ~= 9 or bytes[1] ~= 1 then
        return nil, "unsupported native long position"
    end
    local eid = bytes[2] + bytes[3] * 256 + bytes[4] * 65536 + bytes[5] * 16777216
    local offset = bytes[6] + bytes[7] * 256 + bytes[8] * 65536 + bytes[9] * 16777216
    return eid, offset
end

local NODE_BY_XPOINTER = [[
    SELECT n.eid, a.pid, n.start_offset, n.text_length
    FROM nodes AS n JOIN anchors AS a ON a.eid = n.eid AND a.fragment = n.fragment
    WHERE n.fragment = ? AND n.path = ? AND n.node_index = ?
]]

local function translate_xpointer(db, max_pid, fragment_count, xpointer)
    if type(xpointer) ~= "string" then
        return nil, "invalid normalized XPointer"
    end
    local path, offset_text = xpointer:match(XPOINTER_RE)
    if not path then
        return nil, "invalid normalized XPointer"
    end

    local steps = {}
    for step in path:gmatch("[^/]+") do
        table.insert(steps, step)
    end
    if #steps < 3 or steps[1] ~= "body" then
        return nil, "unsupported normalized XPointer root"
    end
    local fragment_step = steps[2]
    local fragment_index = tonumber(fragment_step:match("^DocFragment%[(%d+)%]$"))
    if fragment_step == "DocFragment" then
        fragment_index = 1
    end
    if not fragment_index then
        return nil, "XPointer does not identify an EPUB document"
    end
    if fragment_index < 1 or fragment_index > fragment_count then
        return nil, "XPointer document is outside EPUB spine"
    end

    local first = steps[3] == "body" and 4 or 3
    local last = #steps
    local node_index = tonumber(steps[last]:match("^text%(%)%[(%d+)%]$"))
    if steps[last] == "text()" or node_index then
        last = last - 1
    end
    local canonical_path = {}
    for i = first, last do
        table.insert(canonical_path, canonical_step(steps[i]))
    end
    local eid, base_pid, start_offset, text_length = query_one(db, NODE_BY_XPOINTER, fragment_index, table.concat(canonical_path, "/"), node_index or 1)
    if not eid then
        return nil, "XPointer text node has no mapped KFX position"
    end
    local character_offset = tonumber(offset_text)
    if character_offset > tonumber(text_length) then
        return nil, "XPointer character offset is outside text node"
    end

    eid = tonumber(eid)
    local eid_offset = tonumber(start_offset) + character_offset
    local pid = tonumber(base_pid) + eid_offset
    return {
        eid = eid,
        eid_offset = eid_offset,
        pid = pid,
        long = encode_long(eid, eid_offset),
        percent = math.min(100, math.max(0, pid * 100.0 / max_pid)),
    }
end

local FIRST_NODE = [[
    SELECT fragment, path, node_index, start_offset, text_length
    FROM nodes WHERE eid = ? AND start_offset = ? AND node_order = 0 LIMIT 1
]]

-- Within an EID the stored text ranges are ordered and disjoint. A boundary
-- belongs to the node on its left. A nested anchor may leave a gap.
local NODE_BY_OFFSET = [[
    SELECT fragment, path, node_index, start_offset, text_length
    FROM nodes WHERE eid = ? AND start_offset < ?
    ORDER BY start_offset DESC, node_order DESC LIMIT 1
]]

local function translate_native(db, max_pid, fragment_count, long_position)
    local eid, offset = PositionMap.decode_long(long_position)
    if not eid then
        return nil, offset
    end
    local query = offset == 0 and FIRST_NODE or NODE_BY_OFFSET
    local fragment, path, node_index, start_offset, text_length = query_one(db, query, eid, offset)
    if not fragment then
        return nil, "native offset has no mapped KFX text node"
    end
    local text_offset = offset - tonumber(start_offset)
    if text_offset > tonumber(text_length) then
        return nil, "native offset is outside KFX element"
    end

    local fragment_step = "DocFragment"
    if tonumber(fragment) > 1 then
        fragment_step = "DocFragment[" .. tonumber(fragment) .. "]"
    end
    local node_step = "text()"
    if tonumber(node_index) > 1 then
        node_step = "text()[" .. tonumber(node_index) .. "]"
    end
    local xpointer = "/body/" .. fragment_step .. "/body/" .. path .. "/" .. node_step .. "." .. text_offset

    local verified = translate_xpointer(db, max_pid, fragment_count, xpointer)
    if not verified or verified.long ~= long_position then
        return nil, "reverse position verification failed"
    end
    verified.xpointer = xpointer
    return verified
end

function PositionMap.translate_xpointer(epub_path, xpointer)
    return with_map(epub_path, translate_xpointer, xpointer)
end

function PositionMap.translate_native(epub_path, long_position)
    return with_map(epub_path, translate_native, long_position)
end
PositionMap.encode_long = encode_long

return PositionMap
