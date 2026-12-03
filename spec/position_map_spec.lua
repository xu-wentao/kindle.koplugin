require("busted.runner")()
local helper = require("spec/test_helper")
local PositionMap = require("lua/lib/position_map")

local INLINE = "/body/DocFragment/body/div/p/em/text().4"
local TAIL = "/body/DocFragment/body/div/p/text()[2].3"

describe("PositionMap", function()
    local epub_path
    local db_path

    before_each(function()
        local stem = os.tmpname()
        os.remove(stem)
        epub_path = stem .. ".epub"
        db_path = PositionMap.sidecar_path(epub_path)
        helper.write_position_db(db_path)
    end)

    after_each(function()
        os.remove(db_path)
    end)

    it("translates an XPointer into native coordinates", function()
        local result = assert(PositionMap.translate_xpointer(epub_path, INLINE))
        assert.equals(1139, result.eid)
        assert.equals(10, result.eid_offset)
        assert.equals(27125, result.pid)
        assert.equals(27125 * 100 / 27309, result.percent)
    end)

    it("translates indexed first steps and implicit text nodes", function()
        local result = assert(PositionMap.translate_xpointer(epub_path, "/body/DocFragment[1]/body/div[1]/p[1]/em[1].4"))
        assert.equals(27125, result.pid)
    end)

    it("uses the indexed spine fragment and supports unsigned EIDs", function()
        local xpointer = "/body/DocFragment[2]/body/p/text().4"
        local result = assert(PositionMap.translate_xpointer(epub_path, xpointer))
        assert.equals(4294967295, result.eid)
        assert.equals(4, result.eid_offset)
        assert.equals(27304, result.pid)
        assert.equals(xpointer, assert(PositionMap.translate_native(epub_path, result.long)).xpointer)
    end)

    it("rejects unmapped and out-of-range XPointers", function()
        assert.is_nil((PositionMap.translate_xpointer(epub_path, "/body/DocFragment/body/p[2]/text().1")))
        assert.is_nil((PositionMap.translate_xpointer(epub_path, "/body/DocFragment/body/p/text().17")))
        assert.is_nil((PositionMap.translate_xpointer(epub_path, "/body/DocFragment[3]/body/p/text().1")))
    end)

    it("round-trips inline and tail text", function()
        for _, xpointer in ipairs({ INLINE, TAIL }) do
            local forward = assert(PositionMap.translate_xpointer(epub_path, xpointer))
            local restored = assert(PositionMap.translate_native(epub_path, forward.long))
            assert.equals(forward.long, restored.long)
            assert.equals(forward.pid, restored.pid)
            assert.equals(xpointer, restored.xpointer)
        end
        assert.equals(14, assert(PositionMap.translate_xpointer(epub_path, TAIL)).eid_offset)
    end)

    it("chooses the left node at boundaries and the first node at zero", function()
        for _, offset in ipairs({ 0, 6 }) do
            local result = assert(PositionMap.translate_native(epub_path, PositionMap.encode_long(1139, offset)))
            assert.equals("/body/DocFragment/body/div/p/text()." .. offset, result.xpointer)
        end
    end)

    it("rejects gaps from nested anchors and absent elements", function()
        assert.is_nil((PositionMap.translate_native(epub_path, PositionMap.encode_long(1138, 0))))
        assert.is_nil((PositionMap.translate_native(epub_path, PositionMap.encode_long(1138, 20))))
        assert.is_nil((PositionMap.translate_native(epub_path, PositionMap.encode_long(9999, 1))))
        local result = assert(PositionMap.translate_native(epub_path, PositionMap.encode_long(1138, 22)))
        assert.equals("/body/DocFragment/body/div/p[2]/text().1", result.xpointer)
    end)

    it("fails cleanly when the map disappears without recreating it", function()
        assert(PositionMap.translate_xpointer(epub_path, INLINE))
        assert(os.remove(db_path))
        local result, err = PositionMap.translate_xpointer(epub_path, INLINE)
        assert.is_nil(result)
        assert.is_string(err)
        assert.is_nil((io.open(db_path, "rb")))
    end)
end)
