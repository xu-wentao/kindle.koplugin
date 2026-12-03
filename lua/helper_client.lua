local DataStorage = require("datastorage")
local ffi = require("ffi")
local ffiUtil = require("ffi/util")
local json = require("json")
local logger = require("logger")
local lfs = require("libs/libkoreader-lfs")
local util = require("util")

require("ffi/posix_h")

local KindleSidecar = require("lua/lib/kindle_sidecar")
local PositionMap = require("lua/lib/position_map")

local C = ffi.C
if not pcall(function()
    return C.fchmod
end) then
    -- Older KOReader ffi headers did not expose fchmod.
    ffi.cdef("int fchmod(int fd, unsigned int mode);")
end

local HelperClient = {}
HelperClient.__index = HelperClient

function HelperClient:new(opts)
    local instance = opts or {}
    setmetatable(instance, self)
    return instance
end

function HelperClient:setSettings(settings)
    self.settings = settings or {}
end

function HelperClient:getPluginPath()
    return DataStorage:getFullDataDir() .. "/plugins/kindle.koplugin"
end

function HelperClient:getBinaryPath()
    if self.binary_path then
        return self.binary_path
    end

    return self:getPluginPath() .. "/kindle-helper"
end

function HelperClient:binaryExists()
    local handle = io.open(self:getBinaryPath(), "rb")
    if handle then
        handle:close()
        return true
    end

    return false
end

local PROGRESS_PATTERN = "^PROGRESS (%d+) (%d+)$"

local function consumeProgressLine(line, on_progress, diagnostics)
    if line == "KINDLE_HELPER_DONE" then
        return true, true
    end
    local done, total = line:match(PROGRESS_PATTERN)
    if done and on_progress then
        return on_progress(tonumber(done), tonumber(total)) ~= false, false
    end
    if line ~= "" then
        table.insert(diagnostics, line)
    end
    return true, false
end

-- Read complete stderr lines while the helper is still running. A conversion
-- writes one PROGRESS line per finished section; the UI callback must see it
-- before the process exits, or the e-ink dialog never moves.
local function drainProgress(stderr_path, offset, pending, on_progress, diagnostics)
    local handle = io.open(stderr_path, "rb")
    if not handle then
        return offset, pending, true, false
    end
    handle:seek("set", offset)
    local chunk = handle:read("*a") or ""
    handle:close()
    if chunk == "" then
        return offset, pending, true, false
    end
    pending = pending .. chunk
    offset = offset + #chunk
    local helper_done = false
    while true do
        local newline = pending:find("\n", 1, true)
        if not newline then
            break
        end
        local line = pending:sub(1, newline - 1):gsub("\r$", "")
        pending = pending:sub(newline + 1)
        local keep_going, finished = consumeProgressLine(line, on_progress, diagnostics)
        if finished then
            helper_done = true
        end
        if not keep_going then
            return offset, pending, false, helper_done
        end
    end
    return offset, pending, true, helper_done
end

local function shellCommand(args, stderr_path)
    -- The sentinel is written after the helper exits, including when the helper
    -- itself fails. Polling for it is how the UI knows the process is done
    -- without a blocking read on the JSON pipe.
    return util.shell_escape(args)
        .. " 2>"
        .. util.shell_escape({ stderr_path })
        .. "; echo KINDLE_HELPER_DONE >> "
        .. util.shell_escape({ stderr_path })
end

-- Blocking path used by key extraction and by conversions that have no UI
-- coroutine to paint into. stdout is exactly one JSON object.
local function runBlocking(args, stderr_path)
    local handle = io.popen(shellCommand(args, stderr_path))
    if not handle then
        return nil
    end
    local output = handle:read("*a") or ""
    handle:close()
    return output
end

local function reap(pid)
    while not ffiUtil.isSubProcessDone(pid, true) do
    end
end

-- Trapper:wrap resumes its coroutine once. Further yields return to the tap
-- handler unless we schedule the next resume ourselves, the same way
-- Trapper:info does. Without this the progress dialog never moves.
local function pauseForUi(seconds)
    local thread = coroutine.running()
    local UIManager = require("ui/uimanager")
    local resume
    resume = function()
        if coroutine.status(thread) == "suspended" then
            coroutine.resume(thread, true)
        end
    end
    UIManager:scheduleIn(seconds, resume)
    local resumed = coroutine.yield(seconds)
    UIManager:unschedule(resume)
    return resumed
end

-- Live path. The helper runs in its own process group, via KOReader's fork
-- wrapper, so a tap can stop the converter and every child it started.
-- stderr is a file because the stdout pipe must stay the JSON result.
local function runStreaming(args, stderr_path, on_progress, diagnostics)
    local pid, read_fd = ffiUtil.runInSubProcess(function(_, child_write_fd)
        C.dup2(child_write_fd, 1)
        C.close(child_write_fd)
        os.execute(shellCommand(args, stderr_path))
    end, true)
    if not pid then
        return nil, read_fd or "failed to start helper process"
    end

    local offset, pending, continue_run, helper_done = 0, "", true, false
    local check_interval_sec = 0.25
    -- Yield before every read. The scheduled resume paints the dialog first,
    -- and only then is new stderr visible.
    while continue_run and not helper_done do
        local resumed = pauseForUi(check_interval_sec)
        if resumed == false then
            continue_run = false
            break
        end
        local finished
        offset, pending, continue_run, finished = drainProgress(stderr_path, offset, pending, on_progress, diagnostics)
        helper_done = helper_done or finished == true
        if not continue_run or (on_progress and on_progress("poll") == false) then
            continue_run = false
            break
        end
    end

    local output = ""
    if continue_run then
        output = ffiUtil.readAllFromFD(read_fd)
        reap(pid)
    else
        C.close(read_fd)
        ffiUtil.terminateSubProcess(pid)
        reap(pid)
    end
    return output, nil, continue_run, offset, pending
end

function HelperClient:_run(args, on_progress)
    if self.runner then
        return self.runner(args, on_progress)
    end

    if not self:binaryExists() then
        logger.warn("KindlePlugin: kindle-helper binary not found at", self:getBinaryPath())
        return nil, "kindle-helper binary not found at " .. self:getBinaryPath()
    end

    local tmp_stderr = os.tmpname()
    logger.dbg("KindlePlugin: running helper:", util.shell_escape(args))
    local diagnostics = {}
    local output, err, continue_run, offset, pending
    local stream = on_progress and coroutine.running() and ffiUtil.getNonBlockingReadSize
    if stream then
        output, err, continue_run, offset, pending = runStreaming(args, tmp_stderr, on_progress, diagnostics)
    else
        output = runBlocking(args, tmp_stderr)
        continue_run = output ~= nil
        offset, pending = 0, ""
        if not output then
            err = "failed to start helper process"
        end
    end
    if output == nil and err then
        os.remove(tmp_stderr)
        logger.warn("KindlePlugin: failed to start helper process:", err)
        return nil, err
    end

    offset, pending = drainProgress(tmp_stderr, offset or 0, pending or "", on_progress, diagnostics)
    if pending ~= "" then
        consumeProgressLine(pending:gsub("\r$", ""), on_progress, diagnostics)
    end
    if #diagnostics > 0 then
        logger.dbg("KindlePlugin: helper stderr:", table.concat(diagnostics, "\n"):sub(1, 500))
    end
    os.remove(tmp_stderr)

    if not continue_run then
        logger.info("KindlePlugin: helper cancelled by user")
        return nil, "cancelled"
    end

    logger.dbg("KindlePlugin: helper stdout length:", #output)

    local ok, decoded = pcall(json.decode, output)
    if not ok then
        logger.warn("KindlePlugin: failed to decode helper JSON, raw output:", output:sub(1, 200))
        return nil, "invalid helper JSON"
    end

    return decoded
end

function HelperClient:convert(input_path, output_path, on_progress)
    logger.info("KindlePlugin: converting", input_path, "->", output_path)
    local result, err = self:_run({
        self:getBinaryPath(),
        "convert",
        "--input",
        input_path,
        "--output",
        output_path,
        "--cache-dir",
        self.settings.cache_dir or "",
    }, on_progress)
    if result then
        if result.ok then
            logger.info("KindlePlugin: conversion succeeded:", result.output_path)
        else
            logger.warn("KindlePlugin: conversion failed:", result.code, result.message)
        end
    else
        logger.warn("KindlePlugin: convert failed:", err)
    end
    return result, err
end

--- Translate a KOReader XPointer into Kindle's exact long and short position.
function HelperClient:translatePosition(epub_path, xpointer)
    return PositionMap.translate_xpointer(epub_path, xpointer)
end

function HelperClient:translateNativePosition(epub_path, long_position)
    return PositionMap.translate_native(epub_path, long_position)
end

--- Find Kindle Reader Data Store frequent-state files next to a KFX book.
--- Current Kindle firmware explicitly reparses *.yjf on book open; .yjr is the
--- rare-state store and is not a KFX last-page authority.
local function positionSidecars(native_path)
    local stem = native_path:gsub("%.%w+$", "")
    local sidecar_dir = stem .. ".sdr"
    local candidates = {}
    local opened = io.open(sidecar_dir, "rb")
    if opened then
        opened:close()
    end
    if lfs.attributes(sidecar_dir, "mode") ~= "directory" then
        return candidates
    end
    for name in lfs.dir(sidecar_dir) do
        local extension = name:match("%.(%w+)$")
        if extension == "yjf" then
            local path = sidecar_dir .. "/" .. name
            if lfs.attributes(path, "mode") == "file" then
                table.insert(candidates, path)
            end
        end
    end
    -- Newest first; the freshly written sidecar is the authority.
    table.sort(candidates, function(a, b)
        return (lfs.attributes(a, "modification") or 0) > (lfs.attributes(b, "modification") or 0)
    end)
    return candidates
end

local function readSidecarBytes(data)
    local store, err = KindleSidecar.parse(data)
    if not store then
        return nil, err
    end
    -- Match the helper's policy: lpr wins regardless of timestamp, then the
    local best_position, best_timestamp, best_score
    for _, name in ipairs({ "lpr", "updated_lpr", "erl" }) do
        for _, obj in ipairs(KindleSidecar.objects(store, name)) do
            local position, timestamp = KindleSidecar.position_from_object(obj)
            if position then
                local long, pid = position:match("^([^:]+):(%d+)$")
                if long and pid then
                    local score = (name == "lpr" and 1e15 or 0) + (timestamp or -1)
                    if not best_score or score > best_score then
                        best_score = score
                        best_timestamp = timestamp
                        best_position = position
                    end
                end
            end
        end
    end
    if not best_position then
        return nil, "sidecar has no readable last-page position"
    end
    local long, pid = best_position:match("^([^:]+):(%d+)$")
    return {
        store = store,
        long = long,
        pid = tonumber(pid),
        timestamp_ms = best_timestamp,
    }
end

local function readSidecarPosition(path)
    local handle = io.open(path, "rb")
    if not handle then
        return nil, "cannot open sidecar"
    end
    local data = handle:read("*a")
    handle:close()
    return readSidecarBytes(data)
end

local function writeSidecarPosition(path, long_position, pid, timestamp_ms)
    local handle = io.open(path, "rb")
    if not handle then
        return nil, "cannot open sidecar"
    end
    local data = handle:read("*a")
    handle:close()
    local store, err = KindleSidecar.parse(data)
    if not store then
        return nil, err
    end
    local roundtrip = KindleSidecar.encode(store)
    if roundtrip ~= data then
        return nil, "KRDS round-trip changed unmodified data"
    end
    local position = long_position .. ":" .. pid
    local timestamp = timestamp_ms or math.floor(os.time() * 1000)
    for _, name in ipairs({ "lpr", "updated_lpr", "erl" }) do
        for _, obj in ipairs(KindleSidecar.objects(store, name)) do
            KindleSidecar.set_object_position(obj, position, timestamp)
        end
    end
    for _, obj in ipairs(KindleSidecar.objects(store, "fpr")) do
        local current = KindleSidecar.position_from_object(obj)
        local current_pid = current and tonumber((current:match(":(%d+)$"))) or -1
        if current_pid < pid then
            KindleSidecar.set_object_position(obj, position, timestamp)
        end
    end
    for _, obj in ipairs(KindleSidecar.objects(store, "sync_lpr")) do
        local first = obj.values and obj.values[1]
        if first and first.tag == 0 then
            first.value = true
        end
    end

    local encoded = KindleSidecar.encode(store)
    if not encoded then
        return nil, "KRDS re-encode failed"
    end
    -- Verify the rewrite on the encoded bytes before replacing the file.
    local verified = readSidecarBytes(encoded)
    if not verified or verified.long ~= long_position or verified.pid ~= pid then
        return nil, "KRDS position readback mismatch"
    end
    local permissions = lfs.attributes(path, "permissions")
    if type(permissions) ~= "string" or #permissions < 9 then
        return nil, "cannot read sidecar permissions"
    end
    local mode = 0
    local mode_bit = 256
    for i = 1, 9 do
        if permissions:sub(i, i) ~= "-" then
            mode = mode + mode_bit
        end
        mode_bit = mode_bit / 2
    end
    local temp_path = path .. ".kindle-tmp." .. tostring(os.time())
    local temp = io.open(temp_path, "wb")
    if not temp then
        return nil, "cannot create temporary sidecar"
    end
    temp:write(encoded)
    if C.fchmod(C.fileno(temp), mode) ~= 0 then
        local mode_error = ffi.errno()
        temp:close()
        os.remove(temp_path)
        return nil, "cannot preserve sidecar permissions: errno " .. mode_error
    end
    local synced, sync_error = ffiUtil.fsyncOpenedFile(temp, true)
    temp:close()
    if not synced then
        os.remove(temp_path)
        return nil, "cannot sync temporary sidecar: " .. tostring(sync_error)
    end
    local renamed, rename_error = os.rename(temp_path, path)
    if not renamed then
        os.remove(temp_path)
        return nil, "cannot replace sidecar: " .. tostring(rename_error)
    end
    local directory_synced, directory_error = ffiUtil.fsyncDirectory(path)
    if not directory_synced then
        return nil, "cannot sync sidecar directory: " .. tostring(directory_error)
    end
    return true
end

local function validNativeContentKey(content_key)
    return type(content_key) == "string"
        and ((#content_key == 10 and content_key:match("^B[A-Z0-9]+$")) or (#content_key == 32 and content_key:match("^[A-F0-9]+$")))
end

--- Whether a readable Kindle Reader Data Store sidecar exists for this book.
function HelperClient:nativeProgressAvailable(content_key, native_path)
    local pattern = self.native_path_pattern or "^/mnt/us/documents/.+%.kfx$"
    if not validNativeContentKey(content_key) or type(native_path) ~= "string" or not native_path:match(pattern) then
        return false
    end

    if self.native_progress_available ~= nil then
        if type(self.native_progress_available) == "function" then
            return self.native_progress_available(content_key, native_path) == true
        end
        return self.native_progress_available == true
    end
    if self.native_progress_runner or self.native_progress_reader then
        return true
    end

    for _, sidecar in ipairs(positionSidecars(native_path)) do
        if readSidecarPosition(sidecar) then
            return true
        end
    end
    return false
end

--- Save an exact position through the Kindle Reader Data Store sidecars.
function HelperClient:saveNativeProgress(content_key, native_path, position)
    if not validNativeContentKey(content_key) then
        return false, "invalid Kindle content key"
    end
    local pattern = self.native_path_pattern or "^/mnt/us/documents/.+%.kfx$"
    if type(native_path) ~= "string" or not native_path:match(pattern) then
        return false, "invalid native path"
    end
    if type(position) ~= "table" or type(position.long) ~= "string" or type(position.pid) ~= "number" then
        return false, "invalid native position"
    end
    if self.native_progress_runner then
        return self.native_progress_runner(content_key, native_path, position)
    end

    if type(position.percent) ~= "number" or position.percent < 0 or position.percent > 100 then
        return false, "invalid native percent"
    end

    local written_any = false
    local last_error
    for _, sidecar in ipairs(positionSidecars(native_path)) do
        -- Only mutate a KFX frequent-state file that actually exposes a
        -- readable last-page position. Rare-state .yjr files are never
        -- candidates here, even if they happen to contain similar objects.
        if readSidecarPosition(sidecar) then
            local ok, write_error = writeSidecarPosition(sidecar, position.long, position.pid)
            if ok then
                written_any = true
            else
                last_error = write_error
                logger.warn("KindlePlugin: sidecar position write failed:", sidecar, write_error)
            end
        end
    end
    if written_any then
        logger.info("KindlePlugin: exact sidecar position saved:", content_key, position.pid)
        return true,
            nil,
            position.percent,
            {
                long = position.long,
                pid = position.pid,
                percent = position.percent,
            }
    end
    return false, last_error or "no Kindle position sidecar is writable"
end

--- Read Kindle's authoritative local last-page-read position.
function HelperClient:readNativeProgress(content_key, native_path)
    if not validNativeContentKey(content_key) then
        return nil, "invalid Kindle content key"
    end
    local pattern = self.native_path_pattern or "^/mnt/us/documents/.+%.kfx$"
    if type(native_path) ~= "string" or not native_path:match(pattern) then
        return nil, "invalid native path"
    end
    if self.native_progress_reader then
        return self.native_progress_reader(content_key, native_path)
    end

    for _, sidecar in ipairs(positionSidecars(native_path)) do
        local result = readSidecarPosition(sidecar)
        if result then
            return {
                long = result.long,
                pid = result.pid,
                timestamp_ms = result.timestamp_ms,
            }
        end
    end
    return nil, "Kindle position sidecar is unavailable"
end

--- One in-process read of everything an exact open/close sync needs: the
--- Kindle position sidecar, its reverse translation, and the forward
--- translation of KOReader's XPointer.
function HelperClient:readCloseState(native_path, epub_path, xpointer)
    local result = { ok = true }
    local native = self:readNativeProgress("B000000000", native_path)
    if native then
        result.native = native
        local translated = self:translateNativePosition(epub_path, native.long)
        if translated then
            result.native_xpointer = translated.xpointer
            result.native_pid = translated.pid
            result.native_percent = translated.percent
        else
            result.native_translate_error = "native reverse translation failed"
        end
    else
        result.native_error = "Kindle position sidecar is unavailable"
    end

    local koreader = self:translatePosition(epub_path, xpointer)
    if koreader then
        result.koreader = koreader
    else
        result.ok = false
        result.koreader_error = "forward translation failed"
    end
    return result
end

--- Extracts the decryption key for a single book (JIT key extraction).
--- @param kfx_path string: Path to the KFX file.
--- @return table|nil: Result table, or nil on error.
--- @return string|nil: Error message if result is nil.
--- Sends one local EPUB to a Send to Kindle address.
--- The password is a process argument and is never logged.
--- @param epub_path string
--- @param mail table: sender, password, kindle_email, smtp_host, smtp_port
--- @return table|nil, string|nil
function HelperClient:sendToKindle(epub_path, mail)
    mail = mail or {}
    logger.info("KindlePlugin: sending", epub_path, "to Kindle from", mail.sender)
    local result, err = self:_run({
        self:getBinaryPath(),
        "send-to-kindle",
        "--input",
        epub_path,
        "--sender",
        mail.sender or "",
        "--password",
        mail.password or "",
        "--kindle-email",
        mail.kindle_email or "",
        "--smtp-host",
        mail.smtp_host or "",
        "--smtp-port",
        tostring(mail.smtp_port or ""),
    })
    if result and result.ok then
        logger.info("KindlePlugin: sent", result.filename, "to Kindle")
    else
        logger.warn("KindlePlugin: Send to Kindle failed:", result and result.message or err)
    end
    return result, err
end

function HelperClient:extractBookKey(kfx_path)
    local cache_dir = self.settings.cache_dir or ""
    logger.info("KindlePlugin: extracting key for", kfx_path)
    local result, err = self:_run({
        self:getBinaryPath(),
        "extract-key",
        "--input",
        kfx_path,
        "--cache-dir",
        cache_dir,
    })
    if result then
        if result.ok then
            logger.info("KindlePlugin: key extracted for", result.book_id)
        else
            logger.warn("KindlePlugin: key extraction failed:", result.message, result.detail or "")
        end
    else
        logger.warn("KindlePlugin: key extraction failed:", err)
    end
    return result, err
end

return HelperClient
