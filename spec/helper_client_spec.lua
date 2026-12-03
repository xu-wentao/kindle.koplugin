-- Tests for HelperClient module

require("busted.runner")()
local helper = require("spec/test_helper")

-- Byte-exact KRDS fixture with updated_lpr (timestamp 1000) and lpr
-- (timestamp 1100) objects.
local SIDECAR_HEX = "00000000001ab1260200000000000000010100000002"
    .. "fe00000b757064617465645f6c70720300000e4153634541414141414141413a33"
    .. "0200000000000003e802ffffffffffffffff0300000003000000ff"
    .. "fe0000036c707207020300000e4153634541414141414141413a33"
    .. "02000000000000044cff"

local function sidecar_store()
    return (SIDECAR_HEX:gsub("%x%x", function(byte)
        return string.char(tonumber(byte, 16))
    end))
end

local function non_position_sidecar_store()
    -- Keep a byte-valid KRDS container with the same child values, but rename
    -- the position-bearing objects to unknown names. This mirrors Kindle .yjr
    -- stores that contain preferences/annotations/metrics but no LPR authority.
    return sidecar_store():gsub("updated_lpr", "abcdefghijk"):gsub("lpr", "foo")
end

describe("HelperClient", function()
    local HelperClient
    local tmpdir
    local client_opts
    local epub_path
    local kfx_path
    local db_path

    setup(function()
        helper.setup_complete()
    end)

    before_each(function()
        HelperClient = require("lua/helper_client")
        client_opts = { native_path_pattern = "%.kfx$" }

        tmpdir = os.tmpname()
        os.remove(tmpdir)
        require("libs/libkoreader-lfs").mkdir(tmpdir)
        epub_path = tmpdir .. "/book.epub"
        db_path = tmpdir .. "/book.positions.sqlite"
        helper.write_position_db(db_path)

        kfx_path = tmpdir .. "/book.kfx"
        local source = io.open(kfx_path, "wb")
        source:close()
        require("libs/libkoreader-lfs").mkdir(tmpdir .. "/book.sdr")
        local sidecar = io.open(tmpdir .. "/book.sdr/book.yjf", "wb")
        sidecar:write(sidecar_store())
        sidecar:close()
    end)

    after_each(function()
        os.remove(db_path)
        os.remove(tmpdir .. "/book.sdr/book.yjf")
        os.remove(tmpdir .. "/book.sdr")
        os.remove(kfx_path)
        os.remove(tmpdir)
    end)

    describe("initialization", function()
        it("should accept helper_client in constructor", function()
            local mock_client = {}
            local client = HelperClient:new(mock_client)
            assert.equals(mock_client, client)
        end)
    end)

    describe("_run", function()
        it("should use runner function when available", function()
            local args_passed = nil
            local client = HelperClient:new({
                runner = function(args)
                    args_passed = args
                    return { ok = true }
                end,
            })
            local result = client:_run({ "test-binary", "test" })

            assert.is_not_nil(result)
            assert.equals("test", args_passed[2])
        end)

        it("should return error when binary not found", function()
            local client = HelperClient:new({ binary_path = "/nonexistent/binary" })
            local result, err = client:_run({ "/nonexistent/binary", "test" })

            assert.is_nil(result)
            assert.is_string(err)
        end)

        it("reports section progress before the helper exits", function()
            local script = tmpdir .. "/progress-helper.sh"
            local file = assert(io.open(script, "wb"))
            file:write("#!/bin/sh\n")
            file:write("sleep 0.3\n")
            file:write("echo 'PROGRESS 1 2' >&2\n")
            file:write("sleep 0.3\n")
            file:write("echo 'PROGRESS 2 2' >&2\n")
            file:write("printf '%s\n' '{\"ok\":true}'\n")
            file:close()
            os.execute("chmod +x " .. script)

            local seen = {}
            local finished = false
            local client = HelperClient:new({ binary_path = script })
            local co = coroutine.create(function()
                local result, err = client:_run({ script, "convert" }, function(done, total)
                    if done == "poll" then
                        return not finished
                    end
                    table.insert(seen, { done, total })
                    return true
                end)
                return result, err
            end)

            local ok, delay_or_result, err = coroutine.resume(co)
            assert.is_true(ok, delay_or_result)
            local polls = 0
            while coroutine.status(co) ~= "dead" do
                polls = polls + 1
                assert.is_true(polls < 40, "progress helper did not finish")
                assert.is_number(delay_or_result)
                os.execute("sleep " .. tostring(delay_or_result))
                ok, delay_or_result, err = coroutine.resume(co, true)
                assert.is_true(ok, delay_or_result)
            end

            assert.is_table(delay_or_result)
            assert.is_true(delay_or_result.ok)
            assert.is_nil(err)
            assert.same({ { 1, 2 }, { 2, 2 } }, seen)
            assert.is_true(polls >= 1)
            os.remove(script)
        end)
    end)

    describe("native position sync", function()
        it("translates an XPointer through the in-process position map", function()
            local client = HelperClient:new(client_opts)
            local result, err = client:translatePosition(epub_path, "/body/DocFragment/body/div/p/em/text().4")

            assert.is_not_nil(result, err)
            assert.equals(1139, result.eid)
            assert.equals(27125, result.pid)
            assert.is_number(result.percent)
        end)

        it("reverse-translates a native long position", function()
            local client = HelperClient:new(client_opts)
            local forward = assert(client:translatePosition(epub_path, "/body/DocFragment/body/div/p/em/text().4"))
            local restored, err = client:translateNativePosition(epub_path, forward.long)

            assert.is_not_nil(restored, err)
            assert.equals(forward.long, restored.long)
            assert.equals("/body/DocFragment/body/div/p/em/text().4", restored.xpointer)
        end)

        it("reads the native sidecar position in-process", function()
            local client = HelperClient:new(client_opts)
            local result, err = client:readNativeProgress("B007N6JEII", kfx_path)

            assert.is_not_nil(result, err)
            assert.equals("AScEAAAAAAAA", result.long)
            assert.equals(3, result.pid)
            assert.equals(1100, result.timestamp_ms)
        end)

        it("writes and reads back exact sidecar progress", function()
            local client = HelperClient:new(client_opts)
            local position = {
                long = "ATwFAACbAAAA",
                pid = 442741,
                percent = 75.5,
            }

            local ok, err, percent, saved = client:saveNativeProgress("B007N6JEII", kfx_path, position)

            assert.is_true(ok, err)
            assert.is_nil(err)
            assert.equals(75.5, percent)
            assert.same({
                long = "ATwFAACbAAAA",
                pid = 442741,
                percent = 75.5,
            }, saved)

            local reread = assert(client:readNativeProgress("B007N6JEII", kfx_path))
            assert.equals("ATwFAACbAAAA", reread.long)
            assert.equals(442741, reread.pid)
        end)

        it("supports exact sidecar progress for PDOC content keys", function()
            local client = HelperClient:new(client_opts)
            local pdoc_key = "5AFAFAA13FFE43ECBE78F0FF3761814C"
            local position = {
                long = "ATwFAACbAAAA",
                pid = 442741,
                percent = 75.5,
            }

            assert.is_true(client:nativeProgressAvailable(pdoc_key, kfx_path))
            local ok, err = client:saveNativeProgress(pdoc_key, kfx_path, position)
            assert.is_true(ok, err)

            local reread = assert(client:readNativeProgress(pdoc_key, kfx_path))
            assert.equals("ATwFAACbAAAA", reread.long)
            assert.equals(442741, reread.pid)
        end)

        it("ignores sibling KRDS stores with no readable last-page position", function()
            local yjr_path = tmpdir .. "/book.sdr/book.yjr"
            local yjr_data = non_position_sidecar_store()
            local yjr = assert(io.open(yjr_path, "wb"))
            yjr:write(yjr_data)
            yjr:close()

            local logger = require("logger")
            local original_warn = logger.warn
            local warnings = 0
            logger.warn = function(...)
                warnings = warnings + 1
                return original_warn(...)
            end

            local client = HelperClient:new(client_opts)
            local ok, err = client:saveNativeProgress("B007N6JEII", kfx_path, {
                long = "ATwFAACbAAAA",
                pid = 442741,
                percent = 75.5,
            })
            logger.warn = original_warn

            assert.is_true(ok, err)
            assert.equals(0, warnings)
            local unchanged = assert(io.open(yjr_path, "rb"))
            assert.equals(yjr_data, unchanged:read("*a"))
            unchanged:close()
            os.remove(yjr_path)
        end)

        it("ignores a position-bearing rare-state .yjr for KFX", function()
            local yjr_path = tmpdir .. "/book.sdr/book.yjr"
            local yjr_data = sidecar_store()
            local yjr = assert(io.open(yjr_path, "wb"))
            yjr:write(yjr_data)
            yjr:close()

            local client = HelperClient:new(client_opts)
            local ok, err = client:saveNativeProgress("B007N6JEII", kfx_path, {
                long = "ATwFAACbAAAA",
                pid = 442741,
                percent = 75.5,
            })

            assert.is_true(ok, err)
            local unchanged = assert(io.open(yjr_path, "rb"))
            assert.equals(yjr_data, unchanged:read("*a"))
            unchanged:close()
            os.remove(yjr_path)
        end)

        it("does not use .yjr as a KFX progress authority when .yjf is unavailable", function()
            local yjr_path = tmpdir .. "/book.sdr/book.yjr"
            local yjr = assert(io.open(yjr_path, "wb"))
            yjr:write(sidecar_store())
            yjr:close()
            os.remove(tmpdir .. "/book.sdr/book.yjf")

            local client = HelperClient:new(client_opts)
            local native, err = client:readNativeProgress("B007N6JEII", kfx_path)

            assert.is_nil(native)
            assert.is_string(err)
            assert.is_false(client:nativeProgressAvailable("B007N6JEII", kfx_path))

            os.remove(yjr_path)
            -- Recreate the normal fixture for after_each.
            local sidecar = assert(io.open(tmpdir .. "/book.sdr/book.yjf", "wb"))
            sidecar:write(sidecar_store())
            sidecar:close()
        end)

        it("should expose a native progress runner seam", function()
            local client = HelperClient:new({
                native_progress_runner = function(asin, path, position)
                    return asin == "B007N6JEII" and path:match("%.kfx$") and position.pid == 442741
                end,
            })
            assert.is_true(client:nativeProgressAvailable("B007N6JEII", "/mnt/us/documents/book.kfx"))
            assert.is_true(client:saveNativeProgress("B007N6JEII", "/mnt/us/documents/book.kfx", { long = "ATwFAACbAAAA", pid = 442741 }))
        end)

        it("reports exact sync only for a readable KRDS sidecar", function()
            local client = HelperClient:new(client_opts)
            assert.is_true(client:nativeProgressAvailable("B007N6JEII", kfx_path))

            local sidecar = assert(io.open(tmpdir .. "/book.sdr/book.yjf", "wb"))
            sidecar:write("not a KRDS store")
            sidecar:close()
            assert.is_false(client:nativeProgressAvailable("B007N6JEII", kfx_path))
        end)

        it("should capability-gate exact sync for unsupported books", function()
            local client = HelperClient:new({ native_progress_available = true })
            assert.is_false(client:nativeProgressAvailable("personal-document", "/mnt/us/documents/book.kfx"))
            assert.is_false(client:nativeProgressAvailable("B007N6JEII", "/tmp/book.kfx"))
        end)

        it("should allow device capability to be overridden for compatibility tests", function()
            local client = HelperClient:new({ native_progress_available = false })
            assert.is_false(client:nativeProgressAvailable("B007N6JEII", "/mnt/us/documents/book.kfx"))
        end)

        it("should reject native progress paths outside the Kindle library", function()
            local invoked = false
            local client = HelperClient:new({
                native_progress_runner = function()
                    invoked = true
                    return true
                end,
            })
            local ok, err = client:saveNativeProgress("B007N6JEII", "/tmp/book.kfx", { long = "ATwFAACbAAAA", pid = 442741 })
            assert.is_false(ok)
            assert.equals("invalid native path", err)
            assert.is_false(invoked)
        end)

        it("reads both close-sync authorities in-process", function()
            local client = HelperClient:new(client_opts)

            local result, err = client:readCloseState(kfx_path, epub_path, "/body/DocFragment/body/div/p/em/text().4")

            assert.is_not_nil(result, err)
            assert.is_truthy(result.ok)
            assert.equals(3, result.native.pid)
            assert.is_string(result.native_translate_error)
            assert.equals(27125, result.koreader.pid)
        end)
    end)

    describe("convert", function()
        it("should call _run with convert command", function()
            local client = HelperClient:new({
                runner = function(args)
                    return { ok = true, output_path = "/output.epub" }
                end,
            })
            client:setSettings({})

            local result = client:convert("/input.kfx", "/output.epub")

            assert.is_not_nil(result)
            assert.is_true(result.ok)
        end)
    end)

    describe("sendToKindle", function()
        it("passes the account to the helper without logging the password", function()
            local logged = {}
            local logger = require("logger")
            local original = logger.info
            logger.info = function(...)
                logged[#logged + 1] = table.concat({ ... }, " ")
            end
            local captured
            local client = HelperClient:new({
                runner = function(args)
                    captured = args
                    return { ok = true, filename = "book.epub" }
                end,
            })

            local result = client:sendToKindle("/books/book.epub", {
                sender = "me@example.com",
                password = "app-password",
                kindle_email = "me@kindle.com",
                smtp_host = "smtp.example.com",
                smtp_port = 587,
            })
            logger.info = original

            assert.is_true(result.ok)
            assert.same({
                client:getBinaryPath(),
                "send-to-kindle",
                "--input",
                "/books/book.epub",
                "--sender",
                "me@example.com",
                "--password",
                "app-password",
                "--kindle-email",
                "me@kindle.com",
                "--smtp-host",
                "smtp.example.com",
                "--smtp-port",
                "587",
            }, captured)
            for _, line in ipairs(logged) do
                assert.is_nil(line:find("app-password", 1, true))
            end
        end)
    end)
end)
