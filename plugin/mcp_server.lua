--[[
================================================================================
grandMA3 MCP plugin - the console side of the ma3-mcp server
================================================================================

The MCP server writes one request at a time to mcp_command.txt. This plugin polls
that file, runs the request inside grandMA3 and writes the answer to
mcp_response.txt. Both files are in the exchange folder:

  macOS:   /Users/Shared/MA3/
  Windows: C:/ProgramData/MA3/
  other:   user variable MCP_IPC_DIR, or  Plugin "MCP Server" "dir=<folder>"

Agents work as the user of the station where the plugin was started. Start it on one station
only, logged in as a user with a profile of its own. Console commands at that station:

  Plugin "MCP Server"                  start (agents may do everything)
  Plugin "MCP Server" "stop"           stop
  Plugin "MCP Server" "status"         print the state
  Plugin "MCP Server" "macros=<n>"     store four macros for the modes at <n>

What agents may do is the global variable MCP_MODE. Every station in the session can change
it, also while an agent is working, with those macros or with one of these:

  SetGlobalVariable "MCP_MODE" "off"       refuse everything
  SetGlobalVariable "MCP_MODE" "read"      only read
  SetGlobalVariable "MCP_MODE" "program"   read and program, no playback
  SetGlobalVariable "MCP_MODE" "full"      also playback and raw commands

Agents can clear their own live programmer in every mode, so that nothing of theirs has to stay
on stage after they were stopped.

Users with the same profile share one programmer. In a session agents therefore do not program
when other users have the profile of theirs. When nobody works as one of those users:

  SetGlobalVariable "MCP_SHARED_PROFILE" "yes"

The start of the plugin sets "full". Changes that reach the whole rig or the whole show (addresses,
adding and deleting fixtures, cloning) can be locked on their own, until the next start:

  SetGlobalVariable "MCP_SETUP" "no"

Runs with Lua 5.4 and 5.5, written for grandMA3 2.5.
Original plugin: https://github.com/Pahegi/ma3-mcp
SPDX-License-Identifier: AGPL-3.0-or-later
================================================================================
--]]

local VERSION = "3.3.0"
local PROTOCOL = 2

local POLL_SECONDS = 0.1        -- how often the command file is read
local HEARTBEAT_SECONDS = 1     -- a long operation reports that it is alive this often
local FRAME_SECONDS = 0.008     -- a long operation gives the console a frame after this time ...
local FRAME_UNITS = 1000        -- ... or after this many channels, so that the desk stays responsive
local KEEP_CHANGES = 200        -- requests that changed something and can still be looked up
local KEEP_READS = 50           -- the same for requests that only read
local LEASE_SECONDS = 120       -- how long a client keeps the live programmer
local LATE_SECONDS = 10         -- after a longer pause of the console, what waits in the command file is too old
local MAX_COMMAND_LENGTH = 4096 -- the console refuses very long commands
local BACKUP_SEQUENCE_NAME = "MCP Backup"
local BACKUP_SEQUENCE_FIRST, BACKUP_SEQUENCE_LAST = 9900, 9999

-- State that has to survive a restart of the plugin. onPC runs every call of the
-- plugin with the same _G, also a second call while the first one is still running.
_G.MCP_SERVER_STATE = _G.MCP_SERVER_STATE or {}
local G = _G.MCP_SERVER_STATE
if not (G.ledger and G.ledger.clients) then
    G.ledger = { byId = {}, changes = {}, reads = {}, clients = {}, since = os.date("%Y-%m-%d %H:%M:%S") }
end
G.changes = G.changes or {}

local function log(text)
    -- The text is an argument, never the format: a "%" in a cue name would raise an error.
    pcall(Printf, "%s", "MCP: " .. tostring(text))
end

-- %c, %s, %a and lower() follow the language settings of the system. On a Mac they also match
-- single bytes inside letters like "ö" and "à". Names from the show can contain those, so
-- everything here works with plain ASCII ranges.
local CONTROL = "\0-\31\127"

local function trim(s)
    return (tostring(s):gsub("^[ \t\r\n]+", ""):gsub("[ \t\r\n]+$", ""))
end

local function lower(s)
    return (tostring(s):gsub("[A-Z]", function(c) return string.char(c:byte() + 32) end))
end

local function round(n)
    if n == nil then return nil end
    return math.floor(n * 1000 + 0.5) / 1000
end

-- A number as a person writes it: 50 and not 50.0.
local function plain(n)
    return (string.format("%.10g", round(n)):gsub(",", "."))
end

-- Seconds since the console started.
local function clock()
    local ok, t = pcall(Time)
    return ok and tonumber(t) or 0
end

-- Stops the current operation with a message that is meant to be read by a person.
-- code: short machine readable name; extra: additional fields for the answer.
local function fail(code, message, extra)
    local e = { code = code, message = message }
    for k, v in pairs(extra or {}) do e[k] = v end
    error(e, 0)
end


-- =============================================================================
-- JSON
-- =============================================================================

local Json = {}
do
    local ARRAY = { __jsontype = "array" }
    local RAW = { __jsontype = "raw" }

    -- Marks a table as an array, so that an empty one is written as [].
    function Json.array(t) return setmetatable(t or {}, ARRAY) end

    -- Text that already is JSON.
    function Json.raw(text) return setmetatable({ text = text }, RAW) end

    local function escape(s)
        if not utf8.len(s) then s = s:gsub("[\128-\255]", "?") end
        s = s:gsub('["\\' .. CONTROL .. "]", function(c)
            if c == '"' then return '\\"' end
            if c == "\\" then return "\\\\" end
            if c == "\n" then return "\\n" end
            if c == "\t" then return "\\t" end
            return string.format("\\u%04x", c:byte())
        end)
        -- Plain ASCII on the wire, so no side has to guess an encoding.
        return (s:gsub(utf8.charpattern, function(c)
            if #c == 1 then return nil end
            local cp = utf8.codepoint(c)
            if cp < 0x10000 then return string.format("\\u%04x", cp) end
            cp = cp - 0x10000
            return string.format("\\u%04x\\u%04x", 0xD800 + (cp >> 10), 0xDC00 + (cp & 0x3FF))
        end))
    end

    local function number(n)
        if n ~= n or n == math.huge or n == -math.huge then return "null" end
        if math.type(n) == "integer" then return string.format("%d", n) end
        if n == math.floor(n) and math.abs(n) < 1e15 then return string.format("%d", math.floor(n)) end
        -- Some systems print a decimal comma.
        return (string.format("%.10g", n):gsub(",", "."))
    end

    local encode
    function encode(v, depth)
        local t = type(v)
        if v == nil then return "null" end
        if t == "boolean" then return v and "true" or "false" end
        if t == "number" then return number(v) end
        if t == "string" then return '"' .. escape(v) .. '"' end
        if t ~= "table" then return '"' .. escape(tostring(v)) .. '"' end
        if depth > 20 then return "null" end
        local mt = getmetatable(v)
        if mt == RAW then return v.text end
        local out = {}
        if mt == ARRAY or #v > 0 then
            for i = 1, #v do out[i] = encode(v[i], depth + 1) end
            return "[" .. table.concat(out, ",") .. "]"
        end
        local keys = {}
        for k in pairs(v) do keys[#keys + 1] = k end
        table.sort(keys, function(a, b) return tostring(a) < tostring(b) end)
        for i, k in ipairs(keys) do
            out[i] = '"' .. escape(tostring(k)) .. '":' .. encode(v[k], depth + 1)
        end
        return "{" .. table.concat(out, ",") .. "}"
    end
    function Json.encode(v) return encode(v, 0) end

    local ESCAPES = { ['"'] = '"', ["\\"] = "\\", ["/"] = "/", b = "\b", f = "\f", n = "\n", r = "\r", t = "\t" }

    local value
    local function space(s, i) return s:find("[^ \t\r\n]", i) or #s + 1 end

    local function text(s, i)
        local out = {}
        while true do
            local j = s:find('["\\]', i)
            if not j then error("JSON: text without an end", 0) end
            out[#out + 1] = s:sub(i, j - 1)
            if s:sub(j, j) == '"' then return table.concat(out), j + 1 end
            local c = s:sub(j + 1, j + 1)
            if c == "u" then
                local cp = tonumber(s:sub(j + 2, j + 5), 16)
                if not cp then error("JSON: bad \\u escape", 0) end
                i = j + 6
                if cp >= 0xD800 and cp < 0xDC00 and s:sub(i, i + 1) == "\\u" then
                    local low = tonumber(s:sub(i + 2, i + 5), 16)
                    if low and low >= 0xDC00 and low < 0xE000 then
                        cp = 0x10000 + ((cp - 0xD800) << 10) + (low - 0xDC00)
                        i = i + 6
                    end
                end
                if cp >= 0xD800 and cp < 0xE000 then cp = 0xFFFD end
                out[#out + 1] = utf8.char(cp)
            else
                if not ESCAPES[c] then error("JSON: bad escape", 0) end
                out[#out + 1] = ESCAPES[c]
                i = j + 2
            end
        end
    end

    function value(s, i, depth)
        if depth > 20 then error("JSON: too deep", 0) end
        i = space(s, i)
        local c = s:sub(i, i)
        if c == '"' then return text(s, i + 1) end
        if c == "{" then
            local t = {}
            i = space(s, i + 1)
            if s:sub(i, i) == "}" then return t, i + 1 end
            while true do
                if s:sub(i, i) ~= '"' then error("JSON: key expected", 0) end
                local k, v
                k, i = text(s, i + 1)
                i = space(s, i)
                if s:sub(i, i) ~= ":" then error("JSON: ':' expected", 0) end
                v, i = value(s, i + 1, depth + 1)
                t[k] = v
                i = space(s, i)
                local sep = s:sub(i, i)
                if sep == "}" then return t, i + 1 end
                if sep ~= "," then error("JSON: ',' expected", 0) end
                i = space(s, i + 1)
            end
        end
        if c == "[" then
            local t = Json.array({})
            i = space(s, i + 1)
            if s:sub(i, i) == "]" then return t, i + 1 end
            while true do
                local v
                v, i = value(s, i, depth + 1)
                t[#t + 1] = v
                i = space(s, i)
                local sep = s:sub(i, i)
                if sep == "]" then return t, i + 1 end
                if sep ~= "," then error("JSON: ',' expected", 0) end
                i = i + 1
            end
        end
        if s:sub(i, i + 3) == "true" then return true, i + 4 end
        if s:sub(i, i + 4) == "false" then return false, i + 5 end
        if s:sub(i, i + 3) == "null" then return nil, i + 4 end
        local num = s:match("^-?%d+%.?%d*[eE]?[+-]?%d*", i)
        if num and tonumber(num) then return tonumber(num), i + #num end
        error("JSON: value expected", 0)
    end

    -- Returns the value, or nil and the reason.
    function Json.decode(s)
        local ok, v, i = pcall(value, s, 1, 0)
        if not ok then return nil, tostring(v) end
        if space(s, i) <= #s then return nil, "JSON: text after the end" end
        return v
    end
end


-- =============================================================================
-- CHECKSUMS
-- =============================================================================

local Hash = {}
do
    local CRC = {}
    for i = 0, 255 do
        local c = i
        for _ = 1, 8 do c = (c & 1) == 1 and (0xEDB88320 ~ (c >> 1)) or (c >> 1) end
        CRC[i] = c
    end

    -- CRC-32 as zlib computes it. onChunk is called now and then for long texts.
    function Hash.crc32(s, onChunk)
        local c = 0xFFFFFFFF
        for from = 1, #s, 4096 do
            local bytes = { s:byte(from, math.min(from + 4095, #s)) }
            for i = 1, #bytes do c = CRC[(c ~ bytes[i]) & 0xFF] ~ (c >> 8) end
            if onChunk and from % 65536 == 1 and from > 1 then onChunk() end
        end
        return c ~ 0xFFFFFFFF
    end

    -- FNV-1a, 64 bit. Used to notice that a cue changed.
    function Hash.new() return { h = 0xcbf29ce484222325 } end
    function Hash.add(state, s)
        local h = state.h
        for i = 1, #s do h = (h ~ s:byte(i)) * 0x100000001b3 end
        state.h = h
    end
    function Hash.text(state) return string.format("%016x", state.h) end
end


-- =============================================================================
-- FILES
-- =============================================================================

local Files = {}
do
    function Files.read(path)
        local f = io.open(path, "rb")
        if not f then return nil end
        local s = f:read("a")
        f:close()
        return s
    end

    local function write(path, mode, s)
        local f, e = io.open(path, mode)
        if not f then return false, e end
        local ok, e2 = f:write(s)
        local closed = f:close()
        return (ok and closed) and true or false, e2
    end
    function Files.write(path, s) return write(path, "wb", s) end
    function Files.append(path, s) return write(path, "ab", s) end

    local function variable(name)
        for _, read in ipairs({
            function() local v = GetVar(UserVars(), name) return v end,
            function() local v = GetVar(GlobalVars(), name) return v end,
        }) do
            local ok, v = pcall(read)
            if ok and v ~= nil and trim(v) ~= "" then return trim(v) end
        end
        return nil
    end

    function Files.directory(override)
        local dir = override or variable("MCP_IPC_DIR")
        if not dir then
            dir = package.config:sub(1, 1) == "/" and "/Users/Shared/MA3" or "C:/ProgramData/MA3"
        end
        return (dir:gsub("[/\\]+$", ""))
    end

    function Files.use(dir)
        Files.dir = dir
        Files.command = dir .. "/mcp_command.txt"
        Files.response = dir .. "/mcp_response.txt"
        Files.journal = dir .. "/mcp_state.json"
        Files.changes = dir .. "/mcp_changes.log"
        Files.sign = dir .. "/mcp_plugin.txt"
        if not Files.append(Files.command, "") then
            pcall(function() CreateDirectoryRecursive(dir) end)
        end
        return Files.append(Files.command, "")
    end
end


-- =============================================================================
-- MODE: WHAT AGENTS MAY DO
-- =============================================================================

local Mode = {}
do
    local VARIABLE = "MCP_MODE"
    Mode.LEVEL = { off = 0, read = 1, program = 2, full = 3 }

    -- The mode as it is saved in the show, or nil. Second result: whether it could be read.
    function Mode.stored()
        local ok, v = pcall(function()
            local value = GetVar(GlobalVars(), VARIABLE)
            return value
        end)
        v = ok and v ~= nil and lower(trim(v)) or ""
        return Mode.LEVEL[v] and v or nil, ok
    end

    -- The mode that counts right now. Anything unclear means "read".
    function Mode.get()
        local v, readable = Mode.stored()
        if not readable then return G.mode or "read" end
        G.mode = v or "read"
        return G.mode
    end

    function Mode.set(mode)
        G.mode = mode
        pcall(function() SetVar(GlobalVars(), VARIABLE, mode) end)
        if Mode.stored() ~= mode then
            pcall(function() Cmd('SetGlobalVariable "' .. VARIABLE .. '" "' .. mode .. '"') end)
        end
    end

    Mode.TEXT = {
        off = "The operator has switched agents off",
        read = "The operator has set agents to read only",
        program = "Playback and raw commands are locked",
    }

    function Mode.require(level, what)
        local mode = Mode.get()
        if Mode.LEVEL[mode] >= Mode.LEVEL[level] then return end
        fail("locked", string.format(
            '%s, so %s was not run. Only the person at the console can change this: SetGlobalVariable "%s" "%s".',
            Mode.TEXT[mode], what or "this", VARIABLE, level), { mode = mode, needs = level })
    end
end

-- A second permission, for what reaches the whole rig or the whole show: addresses, the patch, cloning.
-- The mode counts as well. The start of the plugin gives it, and the operator can take it away, but never the agent.
local Setup = {}
do
    local VARIABLE = "MCP_SETUP"

    function Setup.allowed()
        local ok, v = pcall(function() return GetVar(GlobalVars(), VARIABLE) end)
        return ok and lower(trim(v or "")) == "yes"
    end

    -- From here on this request needs the permission. Ctx:check looks again before every command.
    function Setup.require(ctx, what)
        ctx.setup = what or ctx.setup
        if Setup.allowed() then return end
        fail("locked", "The operator has locked changes to the whole rig, so " .. tostring(ctx.setup)
            .. " was not run. Only the person at the console can change this: SetGlobalVariable \"" .. VARIABLE .. "\" \"yes\".",
            { mode = Mode.get(), needs = "setup" })
    end

    -- At the start of the plugin.
    function Setup.unlock()
        if not Setup.allowed() then pcall(function() SetVar(GlobalVars(), VARIABLE, "yes") end) end
        if not Setup.allowed() then pcall(function() Cmd('SetGlobalVariable "' .. VARIABLE .. '" "yes"') end) end
    end
end


-- =============================================================================
-- ONE STATION, ONE USER
-- =============================================================================

-- Commands act as the user who is logged in at the station, on the programmer of that user.
-- If the plugin also ran at the station of the operator, it would take some of the requests and
-- run them in the programmer of the operator. So the running plugin leaves a sign of life in the
-- folder, and another one does not start as long as that sign changes.
local Station = {}
do
    local SIGN_SECONDS, WATCH_SECONDS = 2, 5
    local NOBODY = "stopped"

    function Station.network(property)
        local ok, v = pcall(function() return Root().MANetSocket:Get(property) end)
        return ok and v ~= nil and tostring(v) or nil
    end

    function Station.user()
        local ok, v = pcall(function() return CurrentUser().name end)
        return ok and v ~= nil and tostring(v) or nil
    end

    -- What is wrong when somebody else logged in here since the plugin was started, or nil.
    function Station.problem()
        local now = Station.user()
        if not G.user or not now or now == G.user then return nil end
        return string.format("The plugin was started as user %s, but user %s is logged in at this station now, so commands would go to the programmer of %s. "
            .. "Log in as %s again, or start the plugin again if agents should work as %s.", G.user, now, now, G.user, now)
    end

    function Station.check()
        local problem = Station.problem()
        if problem then fail("wrong_user", problem) end
    end

    -- What every request has to bring along, from the greeting. It is another one after a restart,
    -- and also when another show is open: then the clients know nothing about the cues any more.
    function Station.visit()
        return string.format("%s/%08x", G.instance, Hash.crc32(Station.network("ShowFile") or ""))
    end

    -- The sign as it is now. An empty one says nothing: it is being written at this moment.
    local function read()
        local text = trim(Files.read(Files.sign) or NOBODY)
        local instance, who = text:match("^(%S+) %d+ (.*)$")
        return text, instance, who
    end

    -- Who else runs the plugin in this folder right now, or nil. Takes a moment.
    function Station.other()
        local before, instance = read()
        if before == NOBODY or (instance and instance == G.instance) then return nil end
        log("looking whether the plugin is running on another station")
        for _ = 1, WATCH_SECONDS * 2 do
            coroutine.yield(0.5)
            G.beat = os.time()
            local now, _, who = read()
            if now == NOBODY then return nil end
            if before == "" then before = now
            elseif now ~= "" and now ~= before then return who or "another station" end
        end
        return nil
    end

    -- Shows that this plugin is running. Returns who took over, if somebody did: another station
    -- may have started while this one did not move for some seconds.
    function Station.sign(first)
        if not first then
            if os.time() - (G.signed or 0) < SIGN_SECONDS then return nil end
            local _, instance, who = read()
            if instance and instance ~= G.instance then return who end
        end
        G.signs, G.signed = (G.signs or 0) + 1, os.time()
        Files.write(Files.sign, string.format("%s %d station %s, user %s\n", G.instance, G.signs,
            Station.network("HostName") or "?", G.user or "?"))
        return nil
    end

    function Station.leave()
        if not Files.sign then return end
        local _, instance = read()
        if instance == G.instance then Files.write(Files.sign, NOBODY .. "\n") end
    end
end


-- =============================================================================
-- MESSAGES
-- =============================================================================

-- Request:  <id>:listattr:MCP2 <length> <crc32>\n<json>
-- Answer:   MCP2 <id> <run|done> <length> <crc32>\n<json>
--
-- Length and checksum tell a complete message from one that is still being written,
-- which happens on network shares. The request looks like the harmless "listattr" of
-- plugin version 2, so an old plugin answers with an error instead of running it.
local Ipc = {}
do
    local waiting            -- an answer that could not be written yet
    local broken, brokenPolls
    local ignored            -- content of the command file that must never run

    local function frame(head, body, onChunk)
        return string.format("%s %d %08x\n", head, #body, Hash.crc32(body, onChunk)) .. body
    end

    function Ipc.flush()
        if not waiting then return true end
        if Files.write(Files.response, waiting) then
            waiting = nil
            return true
        end
        return false
    end

    function Ipc.answer(id, state, tbl, onChunk)
        waiting = frame("MCP2 " .. id .. " " .. state, Json.encode(tbl), onChunk)
        if not Ipc.flush() then log("cannot write " .. Files.response .. " yet, trying again") end
    end

    local function clearCommand(raw)
        -- When the file cannot be emptied, remember what is in it: it must not run (again).
        if Files.write(Files.command, "") then ignored = nil else ignored = raw end
    end

    -- Whatever is in the command file when the plugin starts was meant for an earlier run.
    function Ipc.start()
        local raw = Files.read(Files.command)
        waiting, broken, ignored = nil, nil, nil
        G.ignoredAtStart = nil
        if raw and raw ~= "" then
            G.ignoredAtStart = raw:match("^([A-Za-z0-9%-]+):") or "unknown"
            clearCommand(raw)
            log("ignored a request that was written before the start (" .. G.ignoredAtStart .. ")")
        end
        return Files.write(Files.response, "")
    end

    -- Returns a request table, or nil when there is nothing (complete) to run.
    function Ipc.next()
        Ipc.flush()
        local raw = Files.read(Files.command)
        if not raw or raw == "" then broken = nil return nil end
        if raw == ignored then clearCommand(raw) return nil end

        local id, len, crc, body = raw:match("^([A-Za-z0-9%-]+):listattr:MCP2 (%d+) (%x+)\n(.*)$")
        if id and #body >= tonumber(len) then
            body = body:sub(1, tonumber(len))
            if Hash.crc32(body) == tonumber(crc, 16) then
                broken = nil
                clearCommand(raw)
                local req, why = Json.decode(body)
                if type(req) ~= "table" or req.id ~= id or type(req.op) ~= "string" then
                    Ipc.answer(id, "done", { ok = false, error = { code = "bad_request", ran = "no",
                        message = "The plugin could not read the request (" .. tostring(why or "wrong format") .. "). Nothing was run." } })
                    return nil
                end
                return req
            end
        end

        -- Not complete. It may still be on its way, so give it a few seconds.
        if raw ~= broken then broken, brokenPolls = raw, 0 return nil end
        brokenPolls = brokenPolls + 1
        if brokenPolls < 30 then return nil end
        broken = nil
        clearCommand(raw)
        local old, text = raw:match("^[ \t\r\n]*([A-Za-z0-9%-]+):(.*)$")
        if old and not text:find("MCP2", 1, true) then
            Files.write(Files.response, old .. ":ERR:The MCP plugin on the console is version " .. VERSION ..
                " and needs the MCP server of the same version. Nothing was run.")
            log("refused a request from an old MCP server")
        else
            log("dropped an incomplete request")
            if old then
                Ipc.answer(old, "done", { ok = false, error = { code = "bad_request", ran = "no",
                    message = "The request arrived damaged and was not run." } })
            end
        end
        return nil
    end
end


-- =============================================================================
-- THE RUNNING REQUEST
-- =============================================================================

-- Requests that were run, so that a client can find out what happened after a timeout, and so
-- that none of them ever runs twice.
local Ledger = {}
do
    -- An ID is the name of the client and a number that only goes up: "a1b2c3d4-17".
    local function client(id)
        local name, n = tostring(id):match("^(.+)%-(%d+)$")
        name = name or tostring(id)
        local c = G.ledger.clients[name]
        if not c then
            c = { last = 0, forgotten = 0 }
            G.ledger.clients[name] = c
        end
        return c, tonumber(n) or 0
    end

    function Ledger.begin(id, op, changes)
        local entry = { op = op, state = "running", started = os.time() }
        G.ledger.byId[id] = entry
        local c, n = client(id)
        c.last = math.max(c.last, n)
        local list = changes and G.ledger.changes or G.ledger.reads
        list[#list + 1] = id
        if #list > (changes and KEEP_CHANGES or KEEP_READS) then
            local old = table.remove(list, 1)
            G.ledger.byId[old] = nil
            if changes then
                local before, number = client(old)
                before.forgotten = math.max(before.forgotten, number)
            end
        end
        return entry
    end

    function Ledger.find(id) return G.ledger.byId[id] end

    -- Whether this client went on to later requests already, so this can only be an old copy.
    function Ledger.isOld(id)
        local c, n = client(id)
        return n <= c.last
    end

    -- Whether it may have changed something so long ago that the record of it is gone.
    function Ledger.isForgotten(id)
        local c, n = client(id)
        return n <= c.forgotten
    end

    -- When the plugin starts, whatever was running has ended somewhere in the middle.
    function Ledger.restart()
        for _, e in pairs(G.ledger.byId) do
            if e.state == "running" then e.state = "interrupted" end
        end
    end
end

local Ctx = {}
Ctx.__index = Ctx
do
    function Ctx.new(req)
        local client = type(req.client) == "table" and req.client or {}
        return setmetatable({
            id = req.id,
            op = req.op,
            clientId = tostring(client.id or "?"),
            clientName = tostring(client.name or "MCP client"),
            level = "off",
            show = Station.network("ShowFile"),
            lastBeat = os.time(),
            step = nil,
            touched = false,     -- a command that changes the show was sent
            cleaning = false,    -- the cleanup must finish, whatever the mode says
            warnings = Json.array({}),
            channels = {},       -- what each channel is, looked up once per request
            units = 0,           -- work done in this frame
            total = 0,           -- and in all of them
            frame = clock(),     -- when this frame started
        }, Ctx)
    end

    function Ctx:warn(text) self.warnings[#self.warnings + 1] = text end

    -- Gives the console a frame (or some seconds) and stops here when the operator wants that.
    function Ctx:pause(seconds)
        G.beat = os.time()
        Station.sign()
        if os.time() - self.lastBeat >= HEARTBEAT_SECONDS then
            self.lastBeat = os.time()
            self.beats = (self.beats or 0) + 1
            Ipc.answer(self.id, "run", { op = self.op, step = self.step, beat = self.beats })
        end
        if seconds then coroutine.yield(seconds) else coroutine.yield() end
        self.units, self.frame = 0, clock()
        self:check()
    end

    -- Counts work and gives the console a frame when enough was done in this one.
    function Ctx:work(units)
        self.units, self.total = self.units + units, self.total + units
        if self.held then return end
        if self.units >= FRAME_UNITS or clock() - self.frame >= FRAME_SECONDS then self:pause() end
    end

    -- Runs fn without a pause in it, so nobody can change anything in the meantime.
    function Ctx:atOnce(fn)
        local outer = self.held
        self.held = true
        local ok, result = pcall(fn)
        self.held = outer
        if not ok then error(result, 0) end
        return result
    end

    -- The same at the start of a frame. For a last look before a command that follows at once: the
    -- console waits until both are done.
    function Ctx:hold(fn)
        self:pause()
        return self:atOnce(fn)
    end

    -- Stops here when the operator switched to a lower mode, stopped the plugin or loaded another show.
    function Ctx:check()
        if self.cleaning then return end
        if G.stop then fail("stopped", "The MCP plugin was stopped on the console while this was running.") end
        local show = Station.network("ShowFile")
        if show ~= self.show then
            fail("show_changed", "The show \"" .. tostring(show) .. "\" is open now instead of \"" .. tostring(self.show)
                .. "\", so I stopped. Read what you want to change again before you go on.")
        end
        Mode.require(self.level, "the rest of this")
        if self.setup then Setup.require(self) end
    end

    -- Waits until test() is true. Returns whether it became true.
    function Ctx:waitFor(seconds, test)
        local steps = math.ceil(seconds / 0.05)
        for i = 0, steps do
            if test() then return true end
            if i < steps then self:pause(0.05) end
        end
        return false
    end

    -- Puts all commands from here on into one step for Oops.
    function Ctx:openUndo(label)
        if self.undo or not label then return end
        local ok, h = pcall(function() return CreateUndo(label) end)
        if ok then self.undo, self.undoLabel, G.undo = h, label, h end
    end

    -- Returns the label, to open another step like it.
    function Ctx:closeUndo()
        if not self.undo then return nil end
        pcall(function() CloseUndo(self.undo) end)
        self.undo, G.undo = nil, nil
        return self.undoLabel
    end

    -- Runs one console command. Raises when the console does not say OK.
    --   change = true: this changes what the client asked for ("ran" in the answer)
    function Ctx:cmd(text, change)
        if text:find("[" .. CONTROL .. "]") then fail("bad_argument", "Line breaks are not allowed in a command.") end
        if #text > MAX_COMMAND_LENGTH then
            fail("bad_argument", "This makes a command of " .. #text .. " characters, which is too long for the console. Use groups or fewer fixtures.")
        end
        self:check()
        Station.check() -- also while cleaning up: ClearAll must never hit somebody else
        if self.guard then self.guard() end
        if change then self.touched = true end
        local undo = self.undo
        local ok, answer = pcall(function()
            -- The first argument is a format, like that of Printf. A % in a name would raise an error.
            if text:find("%", 1, true) then
                if undo then return Cmd("%s", undo, text) end
                return Cmd("%s", text)
            end
            if undo then return Cmd(text, undo) end
            return Cmd(text)
        end)
        if not ok then fail("ma3_error", "MA3 raised an error on '" .. text .. "': " .. tostring(answer)) end
        if answer ~= nil and lower(trim(answer)) ~= "ok" then
            fail("ma3_refused", "MA3 answered \"" .. trim(answer) .. "\" to: " .. text, { command = text, answer = trim(answer) })
        end
        return true
    end
end


-- =============================================================================
-- SHOW OBJECTS
-- =============================================================================

local Obj = {}
do
    function Obj.is(v) return v ~= nil and type(v) == "userdata" end

    function Obj.field(h, key)
        local ok, v = pcall(function() return h[key] end)
        if ok then return v end
        return nil
    end

    function Obj.get(h, name)
        local ok, v = pcall(function() return h:Get(name) end)
        if ok then return v end
        return nil
    end

    -- A property as the console shows it where it can be edited, for example "3.00".
    function Obj.text(h, name)
        local ok, v = pcall(function() return h:Get(name, Enums.Roles.Edit) end)
        if not ok or v == nil then v = Obj.get(h, name) end
        if v == nil then return nil end
        if Obj.is(v) then return Obj.name(v) end
        return trim(v)
    end

    -- A property as the console shows it to look at. Some say more there: Cue 2 'Intro'.
    function Obj.shown(h, name)
        local ok, v = pcall(function() return h:Get(name, Enums.Roles.Display) end)
        return ok and v ~= nil and trim(v) or ""
    end

    -- A time property in seconds, or a text when it follows another time ("CueTiming"). How the
    -- console writes times is a setting of each user, but this is the same number for all of them.
    function Obj.time(h, name)
        local v = Obj.get(h, name)
        if v == nil or trim(v) == "" then return nil end
        return tonumber(v) or trim(v)
    end

    function Obj.sameTime(a, b)
        if type(a) ~= "number" or type(b) ~= "number" then return a == b end
        return math.abs(a - b) <= 0.005
    end

    function Obj.name(h)
        local v = Obj.field(h, "name")
        if v == nil or trim(v) == "" then return nil end
        return tostring(v)
    end

    function Obj.no(h) return tonumber(Obj.field(h, "no")) end

    function Obj.addr(h)
        local ok, v = pcall(function() return h:Addr() end)
        return ok and v ~= nil and tostring(v) or nil
    end

    function Obj.class(h)
        local ok, v = pcall(function() return h:GetClass() end)
        return ok and v ~= nil and tostring(v) or nil
    end

    function Obj.parent(h)
        local ok, v = pcall(function() return h:Parent() end)
        return ok and Obj.is(v) and v or nil
    end

    function Obj.children(h)
        local ok, t = pcall(function() return h:Children() end)
        if ok and type(t) == "table" then return t end
        t = {}
        local okCount, n = pcall(function() return h:Count() end)
        if okCount and tonumber(n) then
            for i = 1, n do
                local okPtr, c = pcall(function() return h:Ptr(i) end)
                if okPtr and c then t[#t + 1] = c end
            end
        end
        return t
    end

    function Obj.first(h)
        local ok, c = pcall(function() return h:Ptr(1) end)
        return ok and Obj.is(c) and c or nil
    end

    -- The first object at an address, or nil. Some questions freeze all of Lua in onPC 2.5.1 for
    -- good: a range of pages or executors, and a cell of a fixture that does not exist ("Fixture
    -- 99.1"; "Executor 99.1" does the same). So never pass an address on that came from outside:
    -- see Fixture.at and objectAt.
    function Obj.at(address)
        local ok, t = pcall(function() return ObjectList(address) end)
        return ok and type(t) == "table" and t[1] or nil
    end

    -- Handles stay behind when somebody deletes the object.
    function Obj.alive(h)
        if not Obj.is(h) then return false end
        local ok, v = pcall(function() return IsObjectValid(h) end)
        return not ok or v ~= false
    end

    function Obj.locked(h)
        local ok, v = pcall(function() return h:IsLocked() end)
        return ok and v == true
    end
end


-- =============================================================================
-- USER PROFILES
-- =============================================================================

-- The programmer, the selection and Preview belong to the user profile. Users with the same
-- profile share all of that: what is cleared for one of them is gone for the others too.
local Profile = {}
do
    local VARIABLE = "MCP_SHARED_PROFILE"

    local function profileOf(user)
        local v = Obj.get(user, "Profile")
        if Obj.is(v) then return Obj.name(v) end
        return v ~= nil and trim(v) or nil
    end

    -- The users of the show, and the names of those with the same profile as the user of this
    -- station. nil for what the console does not tell.
    function Profile.users()
        local ok, list = pcall(function() return ShowData().Users:Children() end)
        if not ok or type(list) ~= "table" then return nil end
        local okMe, me, mine = pcall(function() return trim(CurrentUser().name), trim(CurrentProfile().name) end)
        local users, shared = Json.array({}), Json.array({})
        for i, u in ipairs(list) do
            local name, profile = Obj.name(u), profileOf(u)
            users[i] = { name = name, profile = profile }
            if okMe and name ~= me and profile == mine then shared[#shared + 1] = name end
        end
        return users, okMe and shared or nil
    end

    -- Tells why nothing can be programmed here, when somebody at another station could be
    -- working in the same programmer. nil when that cannot happen.
    function Profile.problem()
        local _, shared = Profile.users()
        if not shared or #shared == 0 then return nil end
        local status = lower(Station.network("Status") or ""):gsub("[^a-z]", "")
        if status == "standalone" or status == "idlemaster" then return nil end
        local ok, allowed = pcall(function() return GetVar(GlobalVars(), VARIABLE) end)
        if ok and lower(trim(allowed or "")) == "yes" then return nil end
        return "User " .. tostring(Station.user()) .. ", as whom I work, has the same user profile as " .. table.concat(shared, ", ")
            .. ". They would share one programmer and one Preview, so I could clear or store what somebody else is working on. "
            .. "Nothing can be programmed until the user of this station has a profile of its own (Menu > Settings > User Configuration). When it is certain that nobody works as "
            .. table.concat(shared, " or ") .. ", the person at the console can also allow it: SetGlobalVariable \"" .. VARIABLE .. "\" \"yes\"."
    end

    function Profile.check()
        local problem = Profile.problem()
        if problem then fail("shared_profile", "Nothing was changed. " .. problem) end
    end
end

-- Cue numbers are handled as thousandths, as the console stores them: 1.5 is 1500.
local function cueText(k)
    local whole, rest = k // 1000, k % 1000
    if rest == 0 then return string.format("%d", whole) end
    return (string.format("%d.%03d", whole, rest):gsub("0+$", ""))
end

-- What the console itself removes from names, plus anything that could end the quotes.
local function cleanName(name)
    if name == nil then return nil end
    local s = tostring(name):gsub("[" .. CONTROL .. "]", " "):gsub('[\\"$&*?,.;^{}|~]', "")
    s = trim(s)
    if s == "" then return nil end
    return s
end


-- =============================================================================
-- FIXTURES AND CHANNELS
-- =============================================================================

local Fixture = {}
do
    -- The number under which the console knows a fixture or a cell, nil for what is none.
    local function patchIndex(h)
        local n = tonumber(Obj.field(h, "SubfixtureIndex"))
        return n and n < 0xFFFFFFFF and math.floor(n) or nil
    end

    local function handle(sf)
        local ok, h = pcall(function() return GetSubfixture(sf) end)
        return ok and h or nil
    end

    -- What a (sub)fixture is: { fid = 201, cell = 3, name = "..." }
    function Fixture.info(ctx, sf)
        ctx.fixtures = ctx.fixtures or {}
        local f = ctx.fixtures[sf]
        if f then return f end
        f = { sf = sf, above = {} }
        ctx.fixtures[sf] = f
        local h = handle(sf)
        if not h then return f end
        f.name = Obj.name(h)
        f.fid = tonumber(Obj.field(h, "fid"))
        f.patch = Obj.field(h, "patch")
        if f.patch ~= nil then f.patch = trim(f.patch) if f.patch == "" then f.patch = nil end end
        f.cid = tonumber(Obj.field(h, "cid"))
        -- The address for the command line: "Fixture 201", "Fixture 201.1.3" or "Channel 5".
        local ok, address = pcall(function() return h:ToAddr() end)
        f.address = ok and address ~= nil and trim(address) or nil
        -- What is above it, the nearest first. A cell belongs to a fixture, and a fixture can be
        -- inside a grouping fixture and still have an ID of its own.
        f.above = {}
        local p, cell = Obj.parent(h), tostring(Obj.no(h) or "?")
        while p and patchIndex(p) and #f.above < 8 do
            f.above[#f.above + 1] = patchIndex(p)
            local fid = tonumber(Obj.field(p, "fid"))
            if fid then f.parentFid = f.parentFid or fid
            elseif not f.parentFid then cell = tostring(Obj.no(p) or "?") .. "." .. cell end
            p = Obj.parent(p)
        end
        if f.fid then f.parentFid = nil end
        if f.parentFid then f.cell = cell:find(".", 1, true) and cell or tonumber(cell) or cell end
        return f
    end

    -- How a fixture is written in results: 12, "201.3" or its name.
    function Fixture.label(f)
        if f.fid then return f.fid end
        if f.parentFid then return f.parentFid .. "." .. tostring(f.cell or f.name or "?") end
        return f.name or ("patch index " .. tostring(f.sf))
    end

    function Fixture.count()
        local ok, n = pcall(function() return GetSubfixtureCount() end)
        return ok and tonumber(n) or 0
    end

    -- The fixture or cell as it is written in results, 201 or "201.1.3", or nil. The cells are looked
    -- up one level after the other: asking for one that does not exist freezes the console, see Obj.at.
    function Fixture.at(label)
        local fid, cells = tostring(label):match("^(%d+)([%d%.]*)$")
        local h = fid and Obj.at("Fixture " .. fid)
        for no in (cells or ""):gmatch("%d+") do
            local found
            for _, c in ipairs(h and Obj.children(h) or {}) do
                if Obj.no(c) == tonumber(no) then found = c break end
            end
            h = found
        end
        return h
    end

    -- Patch index of a fixture ID.
    function Fixture.find(fid)
        local h = Fixture.at(fid)
        local sf = h and patchIndex(h)
        if not sf then fail("not_found", "There is no fixture " .. tostring(fid) .. " in the patch.") end
        return sf
    end

    -- Patch indices of what is right below a fixture: its cells, or the fixtures inside a grouping
    -- fixture.
    function Fixture.children(ctx, sf)
        ctx.children = ctx.children or {}
        local list = ctx.children[sf]
        if not list then
            list = {}
            local h = handle(sf)
            for _, c in ipairs(h and Obj.children(h) or {}) do list[#list + 1] = patchIndex(c) end
            ctx.children[sf] = list
        end
        return list
    end

    -- Patch indices of these fixtures and everything below them. A selected fixture is listed
    -- alone, while its values can sit down there.
    function Fixture.family(ctx, set)
        local out = {}
        local function add(sf)
            if out[sf] then return end
            out[sf] = true
            for _, child in ipairs(Fixture.children(ctx, sf)) do add(child) end
            ctx:work(1)
        end
        for sf in pairs(set) do add(sf) end
        return out
    end

    -- The same with everything above them: wherever a command for these fixtures can set something,
    -- see Channel.reached.
    function Fixture.reach(ctx, set)
        local out = Fixture.family(ctx, set)
        for sf in pairs(set) do
            for _, above in ipairs(Fixture.info(ctx, sf).above) do out[above] = true end
        end
        return out
    end
end

local Channel = {}
do
    -- All channels by asking every fixture. Only needed when the console does not
    -- tell which fixture a channel belongs to.
    local function map(ctx)
        if ctx.channelMap then return ctx.channelMap end
        local m = {}
        for i = 0, Fixture.count() - 1 do
            for _, ui in ipairs(Channel.list(ctx, i)) do m[ui] = i end
            ctx:work(1)
        end
        ctx.channelMap = m
        return m
    end

    -- Channel indices of one patch index, without its cells.
    function Channel.list(ctx, sf)
        ctx.channelLists = ctx.channelLists or {}
        local list = ctx.channelLists[sf]
        if not list then
            local ok, t = pcall(function() return GetUIChannels(sf, false) end)
            list = ok and type(t) == "table" and t or {}
            ctx.channelLists[sf] = list
        end
        return list
    end

    -- { ui, sf, fixture, attribute, index } for a channel index. Takes the place of a value too,
    -- see Value.
    function Channel.info(ctx, ui)
        ui = math.floor(ui)
        local c = ctx.channels[ui]
        if c then return c end
        c = { ui = ui }
        ctx.channels[ui] = c
        local ok, u = pcall(function() return GetUIChannel(ui) end)
        u = ok and type(u) == "table" and u or {}
        c.sf, c.index = tonumber(u.sf_index) or map(ctx)[ui], tonumber(u.attr_index)
        if c.sf then
            local f = Fixture.info(ctx, c.sf)
            c.fixture, c.name = Fixture.label(f), f.name
        end
        local okA, a = pcall(function() return GetAttributeByUIChannel(ui) end)
        c.attribute = okA and a and Obj.name(a) or ("Channel " .. ui)
        return c
    end

    -- The channel of an attribute that a (sub)fixture has itself, or nil.   index: of the attribute
    function Channel.of(sf, index)
        local ok, ui = pcall(function() return GetUIChannelIndex(sf, index) end)
        ui = ok and tonumber(ui) or nil
        return ui and ui >= 0 and ui or nil
    end

    -- The channels that a command for an attribute sets when this (sub)fixture is selected: its own
    -- one, otherwise those of the cells below it, otherwise the one of what is above it.
    function Channel.reached(ctx, sf, index)
        local own, out = Channel.of(sf, index), {}
        if own then return { own } end
        local function below(parent)
            for _, child in ipairs(Fixture.children(ctx, parent)) do
                local ui = Channel.of(child, index)
                if ui then out[#out + 1] = ui else below(child) end
            end
        end
        below(sf)
        for _, above in ipairs(#out == 0 and Fixture.info(ctx, sf).above or {}) do
            local ui = Channel.of(above, index)
            if ui then return { ui } end
        end
        return out
    end

    -- The activation group of a channel, nil for none. A command that sets one attribute of such a
    -- group on a fixture also activates the others, for example Tilt with Pan. The second result is the
    -- deactivation group: of those that share one, a fixture can only use one at a time.
    function Channel.group(ctx, ui)
        local c = Channel.info(ctx, ui)
        ctx.groups = ctx.groups or {}
        local g = ctx.groups[c.attribute]
        if not g then
            local ok, a = pcall(function() return GetAttributeByUIChannel(c.ui) end)
            local own = ok and a and Obj.get(a, "ActivationGroup")
            local among = Obj.is(own) and Obj.get(own, "DeactivationGroup")
            g = { own = Obj.is(own) and Obj.addr(own) or nil, among = Obj.is(among) and Obj.addr(among) or nil }
            ctx.groups[c.attribute] = g
        end
        return g.own, g.among
    end

    -- Those of these channels that a store takes out of the same part of a cue without a word, because
    -- the new values are another way to say the same thing: XYZ instead of pan and tilt, HSB instead
    -- of RGB.   rows, stored: tables with channels as keys
    function Channel.displaced(ctx, rows, stored)
        local now, out = {}, {}
        local function each(set, look)
            for ui in pairs(set) do
                local own, among = Channel.group(ctx, ui)
                if among then look(ui, tostring(Channel.info(ctx, ui).sf) .. " " .. among, own) end
                ctx:work(1)
            end
        end
        each(stored, function(_, key, own) now[key] = own end)
        if next(now) ~= nil then each(rows, function(ui, key, own) if now[key] and now[key] ~= own then out[ui] = true end end) end
        return out
    end

    -- What the output of a channel comes from at this moment: a programmer or a part of a cue. The
    -- absolute and the relative value come from different places, see Value. nil for a default value,
    -- and when the console does not tell.
    function Channel.source(ui)
        local ok, source = pcall(function()
            local info = GetRTChannel(GetUIChannel(math.floor(ui)).rt_index).info
            return ui % 1 == 0 and info.cue_part or ui % 1 ~= 0 and info.effect or nil
        end)
        return ok and Obj.is(source) and source or nil
    end

    function Channel.count()
        local ok, n = pcall(function() return GetUIChannelCount() end)
        if ok and tonumber(n) then return tonumber(n) end
        fail("unreadable", "The console does not tell how many channels there are.")
    end
end


-- =============================================================================
-- VALUES
-- =============================================================================

-- The console keeps two values for every channel, an absolute and a relative one. Each of them is
-- stored, released and tracked on its own. So a table of values has two places for a channel:
-- [channel] holds the absolute value and [channel + 0.5] the relative one. "ui" stands for such a
-- place. One value, as it is in the programmer or in a cue:
--   { steps = { { level = 50, ... }, ... }, link = "Preset address", active = true, ... }
--   release: it ends what tracks in from earlier cues, so there are no steps
-- A phaser made of several presets has one in each step instead of the link.
local Value = {}
do
    local SHAPE = { "accel", "decel", "trans", "width" }
    local LAYERS = {
        { at = 0, bit = 2, flag = "has_absolute", level = "absolute", release = "abs_release", remove = "abs_remove", preset = "abs_preset" },
        { at = 0.5, bit = 4, flag = "has_relative", level = "relative", release = "rel_release", remove = "rel_remove", preset = "rel_preset" },
    }
    Value.RELATIVE = 0.5

    -- The place of the relative value of a channel for its absolute one, and the other way round.
    function Value.otherHalf(ui) return ui % 1 == 0 and ui + Value.RELATIVE or math.floor(ui) end

    local function num(v)
        if v == nil then return nil end
        return tonumber(v)
    end

    -- A preset, or nil: a phaser made of several of them comes with a handle that is not valid.
    local function presetOf(h) return Obj.is(h) and Obj.alive(h) and h or nil end

    -- Adds what the console says about a channel to a table of values.
    function Value.read(rows, channel, d)
        -- Whether a store would take this value of the programmer: a bit for each of the two. After
        -- a store both are off. The other masks do not tell that.
        local mask = num(d.mask_active_value)
        local stored = type(d.dict_flags) == "table" and d.dict_flags or nil -- only in a cue
        for _, layer in ipairs(LAYERS) do
            local active = mask == nil or math.floor(mask) & layer.bit ~= 0
            local shown = true
            if stored then
                -- A cue still lists a value that was stored to another of its parts later on.
                shown = stored[layer.flag] ~= 0 and stored[layer.flag] ~= false
            elseif not active and layer.at == 0 then
                -- The programmer shows the output as the absolute value next to a relative one, and
                -- when only a fade or delay was set.
                shown = mask == 0 and math.floor(num(d.mask_active_phaser) or 0) & ~64 == 0
            end
            local v, byHand = { steps = {}, active = active, cooked = (num(d.mask_cooked) or 0) ~= 0 }, false
            for i = 1, 256 do
                local s = d[i]
                if type(s) ~= "table" then break end
                byHand = byHand or (not stored and math.floor(num(s.mask_individual) or 0) & layer.bit ~= 0)
                if s[layer.release] or s[layer.remove] then
                    v.release, v.remove = true, s[layer.remove] and true or nil
                elseif num(s[layer.level]) then
                    local step = { level = num(s[layer.level]) }
                    for _, k in ipairs(SHAPE) do step[k] = num(s[k]) end
                    local preset = math.floor(num(s.mask_integrated) or 0) & layer.bit ~= 0 and presetOf(s.integrated)
                    if preset then step.integrated, step.preset = Obj.addr(preset), preset end
                    v.steps[#v.steps + 1] = step
                end
            end
            if shown and (v.release or #v.steps > 0) then
                v.fade, v.delay = num(d.fade), num(d.delay)
                if #v.steps > 1 then v.speed, v.phase, v.measure = num(d.speed), num(d.phase), num(d.measure) end
                -- In the programmer a value goes on showing the preset that was applied last, also after
                -- somebody changed it. A store drops that, so it does not count.
                v.preset = not byHand and presetOf(d[layer.preset]) or (#v.steps == 1 and v.steps[1].preset or nil)
                v.link = v.preset and Obj.addr(v.preset)
                rows[channel + layer.at] = v
            end
        end
    end

    -- Every preset the value comes from: { [address] = handle }
    function Value.presets(v)
        local out = {}
        if v.link then out[v.link] = v.preset end
        for _, s in ipairs(v.steps) do
            if s.integrated then out[s.integrated] = s.preset end
        end
        return out
    end

    local function f(n)
        if n == nil then return "-" end
        return (string.format("%.4f", n))
    end

    -- Everything about the value as text, for fingerprints. What comes from a preset counts as
    -- that preset and not as its numbers: a cue is not another one when somebody updates a preset.
    function Value.canon(v)
        local out = { v.release and "release" or v.link or "-", v.cooked and "c" or "-", f(v.fade), f(v.delay) }
        for _, s in ipairs(not v.link and v.steps or {}) do
            out[#out + 1] = s.integrated or f(s.level)
            -- A single step has the shape of a phaser in the other layer.
            for _, k in ipairs(#v.steps > 1 and SHAPE or {}) do out[#out + 1] = f(s[k]) end
        end
        for _, k in ipairs(#v.steps > 1 and { "speed", "phase", "measure" } or {}) do out[#out + 1] = f(v[k]) end
        return table.concat(out, " ")
    end

    local function near(a, b)
        if a == nil or b == nil then return a == b end
        return math.abs(a - b) <= 0.05
    end
    Value.near = near

    -- The same content, wherever it comes from. The link to a preset is compared separately.
    function Value.same(a, b)
        if a.release ~= b.release or #a.steps ~= #b.steps then return false end
        for i, s in ipairs(a.steps) do
            if not near(s.level, b.steps[i].level) then return false end
        end
        return true
    end

    -- Whether two values look the same on stage. For a phaser that also takes its speed and shape.
    function Value.looksSame(a, b)
        if not Value.same(a, b) then return false end
        for _, key in ipairs({ "speed", "phase", "measure" }) do
            if not near(a[key], b[key]) then return false end
        end
        for i, s in ipairs(#a.steps > 1 and a.steps or {}) do
            for _, key in ipairs(SHAPE) do
                if not near(s[key], b.steps[i][key]) then return false end
            end
        end
        return true
    end

    -- The same content from the same preset, and just as active. b can be nil.
    function Value.identical(a, b) return b ~= nil and a.link == b.link and a.active == b.active and Value.same(a, b) end

    -- The same for two values that are stored in cues. Their presets have to be the same, not the
    -- numbers in them. b can be nil.
    function Value.stored(a, b)
        if b == nil or a.link ~= b.link or a.release ~= b.release then return false end
        if a.link then return true end
        if #a.steps ~= #b.steps then return false end
        for i, s in ipairs(a.steps) do
            local t = b.steps[i]
            if s.integrated ~= t.integrated or not (s.integrated or near(s.level, t.level)) then return false end
        end
        return true
    end
end

local function sortedKeys(t)
    local keys = {}
    for k in pairs(t) do keys[#keys + 1] = k end
    table.sort(keys)
    return keys
end

local function countKeys(t)
    local n = 0
    for _ in pairs(t) do n = n + 1 end
    return n
end


-- =============================================================================
-- PRESETS
-- =============================================================================

local Preset = {}
do
    -- "4.1" for a preset handle.
    function Preset.ref(h)
        local pool = Obj.parent(h)
        local p, n = pool and Obj.no(pool), Obj.no(h)
        if p and n then return p .. "." .. n end
        return nil
    end

    -- "4.1 Red" for a preset by its address and handle, nil without one.
    function Preset.label(ctx, address, h)
        if not address then return nil end
        ctx.presetLabels = ctx.presetLabels or {}
        local label = ctx.presetLabels[address]
        if not label then
            label = trim((Preset.ref(h) or address) .. " " .. (Obj.name(h) or ""))
            ctx.presetLabels[address] = label
        end
        return label
    end

    function Preset.pools()
        local ok, pools = pcall(function() return DataPool().PresetPools end)
        if not ok or not pools then fail("unreadable", "The preset pools cannot be read.") end
        return Obj.children(pools)
    end

    -- Finds one preset by "4.1", "Preset 4.1" or by its name.
    function Preset.resolve(text)
        local s = trim(text or ""):gsub("^[Pp]reset +", "")
        local pool, no = s:match("^(%d+)%.(%d+)$")
        local name = s:match('^"(.*)"$') or s
        local inPool, poolName = s:match('^(%d+)%."(.+)"$')
        if inPool then pool, name = inPool, poolName end
        if s == "" then fail("bad_argument", "A preset is needed, for example \"4.1\".") end
        local found = {}
        for _, p in ipairs(Preset.pools()) do
            local pNo = Obj.no(p)
            if not pool or tonumber(pool) == pNo then
                for _, h in ipairs(Obj.children(p)) do
                    local hit
                    if no then
                        hit = Obj.no(h) == tonumber(no)
                    else
                        hit = lower(Obj.name(h) or "") == lower(name)
                    end
                    if hit then
                        found[#found + 1] = { h = h, addr = Obj.addr(h), ref = pNo .. "." .. tostring(Obj.no(h)), name = Obj.name(h) }
                    end
                end
            end
        end
        if #found == 1 then return found[1] end
        if #found == 0 then fail("not_found", "There is no preset " .. s .. ". ma3_list_presets shows what exists.") end
        local refs = {}
        for _, p in ipairs(found) do refs[#refs + 1] = p.ref end
        fail("ambiguous", "Several presets are called \"" .. name .. "\": " .. table.concat(refs, ", ") .. ". Use the number.")
    end
end


-- =============================================================================
-- SELECTION
-- =============================================================================

local Selection = {}
do
    local HELP = ' Examples: "1", "1 Thru 10 + 15", "Group 17 + Group 19 Thru 24", "Group \\"All Mac\\"".'

    -- A range as the console takes it. Between two cells of one fixture it only knows the short form:
    -- 201.1 Thru 3, and 201 Thru 210.1 is the first cell of several fixtures.
    local function range(from, to)
        local first, other, last = from:match("^(.*%.)%d+$"), to:match("^(.*%.)(%d+)$")
        if not first or not other then return from .. " Thru " .. to end
        if first == other then return from .. " Thru " .. last end
        if from:match("^%d+(.*)$") == to:match("^%d+(.*)$") then return from:match("^%d+") .. " Thru " .. to end
        fail("bad_argument", "Cannot read \"" .. from .. " Thru " .. to .. "\" as a range of cells. 201.1 Thru 3 are the first three cells of fixture 201, 201 Thru 210.1 is the first cell of each of these fixtures.")
    end

    -- Splits a selection into terms. Only plain selections get through, so nothing else can
    -- be run by way of a fixture list.
    function Selection.parse(text)
        local s = trim(text or "")
        if s == "" then fail("bad_argument", "No fixtures were given." .. HELP) end
        if s:find("[;$/\\=@" .. CONTROL .. "]") then fail("bad_argument", "This is not a fixture selection: " .. s .. "." .. HELP) end
        local parts, op, i, start, quoted = {}, "+", 1, 1, false
        local function add(to) parts[#parts + 1] = { op = op, text = trim(s:sub(start, to)) } end
        while i <= #s do
            local c = s:sub(i, i)
            if c == '"' then quoted = not quoted end
            if not quoted and c == "," then
                fail("bad_argument", "Combine fixtures with + instead of a comma." .. HELP)
            end
            if not quoted and (c == "+" or (c == "-" and s:sub(i - 1, i - 1) == " " and s:sub(i + 1, i + 1) == " ")) then
                add(i - 1)
                op, start = c, i + 1
            end
            i = i + 1
        end
        if quoted then fail("bad_argument", "A quote is missing in: " .. s) end
        add(#s)

        local terms, kind = {}, "Fixture"
        for _, p in ipairs(parts) do
            local rest = p.text
            local word, after = rest:match("^([A-Za-z]+) *(.*)$")
            word = lower(word or "")
            if word == "fixture" then kind, rest = "Fixture", after
            elseif word == "group" then kind, rest = "Group", after
            elseif word:sub(1, 3) == "all" then kind = "Group"
            end
            local term = { op = p.op, kind = kind }
            local from, to = rest:match("^(%d[%d%.]*) +[Tt][Hh][Rr][Uu] *([%d%.]*)$")
            if from then
                term.range = true
                term.text = trim(kind .. " " .. range(from, to))
            elseif rest:match("^%d[%d%.]*$") then
                term.number, term.text = rest, kind .. " " .. rest
            else
                local name = rest:match('^"([^"]+)"$')
                if not name and kind == "Group" and rest ~= "" and not rest:find('"', 1, true)
                    and not lower(rest):find("%f[a-z]at%f[^a-z]") then
                    name = rest
                end
                if not name then fail("bad_argument", "Cannot read \"" .. p.text .. "\" as a fixture selection." .. HELP) end
                term.text = kind .. ' "' .. name .. '"'
            end
            terms[#terms + 1] = term
        end
        if terms[1].op == "-" then fail("bad_argument", "A selection cannot start with -." .. HELP) end
        return terms
    end

    -- The fixtures and cells of a group in the order in which it selects them, as { { sf = 12 } }, or nil when it cannot
    -- be read. MA3 lists them by their patch index, and only the grid tells the order.
    function Selection.members(h)
        local list, data = {}, Obj.get(h, "SelectionData")
        if type(data) ~= "table" then return nil end
        for i, f in ipairs(data) do
            local g = type(f.grid) == "table" and f.grid or {}
            if tonumber(f.sf_index) then
                list[#list + 1] = { sf = math.floor(tonumber(f.sf_index)), tonumber(g.z) or 0, tonumber(g.y) or 0, tonumber(g.x) or 0, i }
            end
        end
        table.sort(list, function(a, b)
            for n = 1, 4 do if a[n] ~= b[n] then return a[n] < b[n] end end
            return false
        end)
        return list
    end

    -- Fixtures and groups that are named one by one have to exist. Fixture numbers are looked up
    -- in another way, because asking for a cell that does not exist freezes the console, see Obj.at.
    function Selection.verify(terms)
        for _, t in ipairs(terms) do
            local there = t.range
            if not there and t.kind == "Fixture" and t.number then there = Fixture.at(t.number) else there = there or Obj.at(t.text) end
            if not there then fail("not_found", t.text .. " does not exist.") end
        end
    end

    -- Patch indices of what is selected now, in selection order.
    function Selection.list()
        local out, seen = {}, {}
        local ok, idx = pcall(function() return SelectionFirst() end)
        while ok and idx ~= nil and not seen[idx] do
            seen[idx] = true
            out[#out + 1] = idx
            ok, idx = pcall(function() return SelectionNext(idx) end)
        end
        return out
    end

    -- Whether all of these patch indices are selected.
    local function holds(wanted)
        local now = {}
        for _, sf in ipairs(Selection.list()) do now[sf] = true end
        for _, sf in ipairs(wanted) do if not now[sf] then return false end end
        return true
    end

    -- Selects one after the other. Within one list the console takes the dots of a cell for all of the
    -- numbers: "Fixture 1 + 201.3" is cell 3 of both. The leading + matters. Without it the console
    -- adds to the selection only while the programmer has no active values, and starts a new selection
    -- as soon as it has some.
    --   look(text, before): called after each of them, with what was selected before it
    function Selection.each(ctx, texts, look)
        Selection.clear(ctx)
        for i, text in ipairs(texts) do
            local before = look and Selection.list()
            ctx:cmd((i > 1 and "+ " or "") .. text)
            if look then look(text, before) end
            ctx:work(10)
        end
    end

    -- Keeps the values in the programmer.
    function Selection.clear(ctx)
        ctx:cmd("ClearSelection")
        if not ctx:waitFor(0.5, function() return #Selection.list() == 0 end) then
            fail("not_applied", "MA3 said OK, but the old selection is still there.")
        end
    end

    -- Replaces the selection of this user in the current environment.
    function Selection.apply(ctx, terms)
        local texts, minus = {}, false
        for i, t in ipairs(terms) do
            texts[i] = t.text
            minus = minus or t.op == "-"
        end
        if minus then
            for i = 2, #terms do texts[i] = terms[i].op .. " " .. texts[i] end
            texts = { table.concat(texts, " ") }
        end
        Selection.each(ctx, texts, function(text, before)
            if not holds(before) then
                fail("not_applied", "MA3 did not add " .. text .. " to the selection, it replaced what was selected. No values were set for these fixtures. "
                    .. "Use one group for them, or one look or call for each part.")
            elseif #texts > 1 and #Selection.list() == #before then
                ctx:warn(text .. " added no fixtures to the selection. Either there are none, or they were selected already.")
            end
        end)
        return Selection.list()
    end

    -- Selects exactly these patch indices.
    function Selection.exactly(ctx, set)
        local n = countKeys(set)
        local function done()
            local now = Selection.list()
            for _, sf in ipairs(now) do if not set[sf] then return false end end
            return #now == n
        end
        if done() then return end
        local texts, line = {}, nil
        for _, sf in ipairs(sortedKeys(set)) do
            local address = Fixture.info(ctx, sf).address
            if not address then fail("unreadable", "The console does not tell the address of fixture " .. tostring(Fixture.label(Fixture.info(ctx, sf))) .. ".") end
            line = line and line .. " + " .. address or address
            if #line > 2000 then texts[#texts + 1], line = line, nil end
        end
        texts[#texts + 1] = line
        Selection.each(ctx, texts)
        if not ctx:waitFor(0.5, done) then fail("not_applied", "MA3 said OK, but it did not select these fixtures: " .. table.concat(texts, " + ") .. ".") end
    end
end


-- =============================================================================
-- PROGRAMMER
-- =============================================================================

local Prog = {}
do
    -- "Normal", or "Preview". Both have a programmer of their own.
    function Prog.environment()
        local ok, v = pcall(function() return CurrentEnvironment().name end)
        return ok and v ~= nil and trim(v) or nil
    end

    -- Adds what the programmer shows for a channel to a table of values, by whichever user; see
    -- Prog.owner. The users have programmers of their own, but the console keeps only one value for a
    -- channel: whoever sets it last takes it away from the others for good, also when it was cleared
    -- again. Returns what the console says about it.
    function Prog.read(rows, channel)
        local ok, d = pcall(GetProgPhaser, channel, false)
        if not ok or type(d) ~= "table" then return nil end
        Value.read(rows, channel, d)
        return d
    end

    -- Every value the programmer shows, on all channels, whether selected or not.
    function Prog.scan(ctx)
        local rows, active, n = {}, 0, Channel.count()
        for channel = 0, n do -- one more than needed, in case a console counts from 1
            Prog.read(rows, channel)
            ctx:work(1)
        end
        for _, v in pairs(rows) do if v.active then active = active + 1 end end
        return { rows = rows, count = countKeys(rows), active = active, channels = n }
    end

    -- The channels in "now" whose value is not exactly the same in "before", as a table of values.
    function Prog.difference(now, before)
        local out = {}
        for ui, v in pairs(now) do
            if not Value.identical(v, before[ui]) then out[ui] = v end
        end
        return out
    end

    -- The users with a profile, as a text.
    local function usersOf(ctx, profile)
        if not ctx.usersOf then
            ctx.usersOf = {}
            for _, u in ipairs(Profile.users() or {}) do
                local others = ctx.usersOf[u.profile or ""]
                ctx.usersOf[u.profile or ""] = (others and others .. ", " or "") .. tostring(u.name)
            end
        end
        return ctx.usersOf[profile] or "the user profile " .. profile
    end

    -- Whose value is it that the programmer shows? The console only tells whose programmer drives
    -- the output of a channel. So it does not tell anything about values that have no output: in
    -- Preview, in Blind, and under a playback with a higher priority. Such a value counts as ours
    -- when it was set through this server and is still the same.
    -- Returns "ours", "not ours" with the names of the users, or "unknown".
    function Prog.owner(ctx, ui, v)
        local source = Prog.environment() == "Normal" and Channel.source(ui)
        if source and Obj.class(source) == "Programmer" then
            local profile = source
            while profile and Obj.class(profile) ~= "UserProfile" do profile = Obj.parent(profile) end
            local name = profile and Obj.name(profile)
            local ok, mine = pcall(function() return CurrentProfile().name end)
            if name and ok and name == mine then return "ours" end
            if name then return "not ours", usersOf(ctx, name) end
        end
        local mine = G.ours and G.ours[ui]
        return mine and Value.same(mine, v) and "ours" or "unknown"
    end

    -- Calls run(names) for the attributes of these channels, each time with exactly the fixtures
    -- selected that have the channel. Attributes of the same fixtures come together: '"Pan" + "Tilt"'.
    --   channels: a table with channels as keys
    function Prog.each(ctx, channels, run)
        local fixtures, groups = {}, {}
        for ui in pairs(channels) do
            local c = Channel.info(ctx, ui)
            fixtures[c.attribute] = fixtures[c.attribute] or {}
            fixtures[c.attribute][c.sf] = true
        end
        for _, attribute in ipairs(sortedKeys(fixtures)) do
            local key = table.concat(sortedKeys(fixtures[attribute]), " ")
            groups[key] = groups[key] or { set = fixtures[attribute], names = {} }
            table.insert(groups[key].names, '"' .. attribute .. '"')
        end
        for _, key in ipairs(sortedKeys(groups)) do
            Selection.exactly(ctx, groups[key].set)
            run(table.concat(groups[key].names, " + "))
        end
    end

    -- Takes these channels out of the programmer of this user. The selection is another one afterwards.
    function Prog.takeOff(ctx, channels)
        Prog.each(ctx, channels, function(names) ctx:cmd("Off Attribute " .. names) end)
    end

    -- Only one MCP client at a time can use the live programmer, because select, set and
    -- store are separate calls that would otherwise get mixed up.
    function Prog.lease(ctx, clearing)
        local l = G.lease
        if l and l.client ~= ctx.clientId then
            local left = l.at + LEASE_SECONDS - os.time()
            if left > 0 then
                fail("busy", "The live programmer is in use by another MCP client (" .. l.name .. ") for up to " .. left
                    .. " more seconds. Nothing was changed. Try again then, or use the tools that work in Preview.", { retry_safe = true })
            end
            if l.dirty and not clearing then
                fail("busy", "The programmer still holds values of another MCP client (" .. l.name .. "), which would end up in your cue. Clear it first with ma3_clear_programmer.")
            end
            l = nil
        end
        G.lease = l or { client = ctx.clientId, dirty = false }
        G.lease.name = ctx.clientName
        G.lease.at = os.time()
        return G.lease
    end
end


-- =============================================================================
-- SEQUENCES AND CUES
-- =============================================================================

local Seq, Cue = {}, {}
do
    function Seq.pool(ctx)
        -- Kept for the whole request: inside Preview the console works with another data pool.
        if not ctx.pool then
            local ok, p = pcall(function() return DataPool().Sequences end)
            if not ok or not p then fail("unreadable", "The sequence pool cannot be read.") end
            ctx.pool = p
        end
        return ctx.pool
    end

    function Seq.find(ctx, no)
        for _, h in ipairs(Obj.children(Seq.pool(ctx))) do
            if Obj.no(h) == no then return h end
        end
        return nil
    end

    -- no = 0: the sequence selected by the user of this station.
    function Seq.resolve(ctx, no, mayBeNew)
        no = tonumber(no) or 0
        if no ~= math.floor(no) or no < 0 or no > 999999 then fail("bad_argument", "The sequence number is not valid.") end
        no = math.floor(no)
        local h, selected
        if no == 0 then
            local ok, s = pcall(function() return SelectedSequence() end)
            if not ok or not s or not Obj.no(s) then
                fail("no_sequence", "No sequence is selected on this station. Pass a sequence number.")
            end
            h, no, selected = s, Obj.no(s), true
        else
            h = Seq.find(ctx, no)
        end
        if not h and not mayBeNew then fail("not_found", "Sequence " .. no .. " does not exist.") end
        return { no = no, h = h, name = h and Obj.name(h), selected = selected or false }
    end

    -- The cues in order, without the OffCue and CueZero every sequence starts with.
    function Seq.cues(seq)
        local out = {}
        if not seq.h then return out end
        for i, h in ipairs(Obj.children(seq.h)) do
            local k = Obj.no(h)
            local name = Obj.name(h)
            local builtin = i <= 2 and (name == "OffCue" or name == "CueZero")
            if k and k > 0 and k < 1000000000 and not builtin then
                out[#out + 1] = { k = math.floor(k + 0.5), h = h }
            end
        end
        table.sort(out, function(a, b) return a.k < b.k end)
        return out
    end

    -- The cue the sequence is in, or was in: the console keeps it after Off.
    function Seq.lastCue(h)
        local cue = Obj.field(h, "CurrentCue")
        if not Obj.is(cue) then cue = Obj.get(h, "CurrentCue") end
        return Obj.is(cue) and Obj.no(cue) and cue or nil
    end

    -- A Yes/No setting of a sequence, nil when the console does not tell.
    local function setting(seq, name)
        local v = seq.h and lower(Obj.text(seq.h, name) or "")
        if not v or v == "" then return nil end
        return not (v == "no" or v == "off" or v == "false" or v == "0")
    end

    -- Whether values track into later cues. This and the next one are on unless somebody
    -- switched them off.
    function Seq.tracks(seq) return setting(seq, "Tracking") ~= false end

    -- What the OffCue does by itself: { k, type, time } when it has a trigger, otherwise nil. The
    -- sequence then switches itself off after its last cue and does not go back to the first one.
    local SELF = { time = true, follow = true, sound = true, bpm = true }
    local function switchesOff(seq)
        local h = seq.h and Obj.first(seq.h)
        local kind = h and Obj.name(h) == "OffCue" and Obj.text(h, "TrigType")
        if not kind or not SELF[lower(kind)] then return nil end
        return { k = Seq.OFF, type = kind, time = Obj.time(h, "TrigTime") or 0 }
    end
    Seq.OFF = math.huge

    -- Whether the first cue comes after the last one.
    function Seq.wraps(seq) return setting(seq, "WrapAround") ~= false and not switchesOff(seq) end

    -- Whether the first cue releases everything, whichever cue that is.
    function Seq.releasesFirst(seq) return setting(seq, "ReleaseFirstCue") ~= false end

    -- The first cue with a higher number than k: { k, h }, or nil.
    function Seq.following(seq, k)
        for _, c in ipairs(Seq.cues(seq)) do
            if c.k > k then return c end
        end
        return nil
    end

    -- What the sequence does after cue "at": { k, type, time } of the cue that plays next with its
    -- trigger, or nil at the end. k is Seq.OFF when the sequence switches itself off.
    --   planned: cues as they are going to be: { [number] = { type, time } }, or false for a cue
    --            that will be gone
    function Seq.goesOn(seq, at, planned)
        local first, after
        local function consider(k, trigger)
            local c = { k = k, type = trigger.type or "Go", time = trigger.time or 0 }
            if not first or k < first.k then first = c end
            if k > at and (not after or k < after.k) then after = c end
        end
        planned = planned or {}
        for _, c in ipairs(Seq.cues(seq)) do
            if planned[c.k] == nil then
                consider(c.k, { type = Obj.text(c.h, "TrigType"), time = Obj.time(c.h, "TrigTime") })
            end
        end
        for k, trigger in pairs(planned) do
            if trigger then consider(k, trigger) end
        end
        return after or switchesOff(seq) or (Seq.wraps(seq) and first or nil)
    end

    -- Whether a sequence or an executor is running.
    function Seq.runs(h)
        local ok, v = pcall(function() return h:IsRunningPlayback() end)
        if not ok then ok, v = pcall(function() return h:HasActivePlayback() end) end -- the name in older versions
        return ok and v == true
    end

    -- Whether the sequence runs, and the number and name of its current cue.
    function Seq.playing(ctx, seq, quick)
        if not seq.h then return false end
        -- A Go shows up one or two frames later, so ask again.
        if not Seq.runs(seq.h) then
            if quick then return false end
            ctx:pause(0.1)
            if not Seq.runs(seq.h) then return false end
        end
        local cue = Seq.lastCue(seq.h)
        return true, cue and math.floor(Obj.no(cue) + 0.5) or nil, cue and Cue.name(cue) or nil
    end

    -- Where the sequence is, as a text to compare.
    function Seq.position(seq)
        if not seq.h then return "" end
        local cue = Seq.lastCue(seq.h)
        return tostring(Seq.runs(seq.h)) .. " " .. tostring(cue and Obj.no(cue))
    end

    -- The sequence, and all others with the same cues ("Assign Sequence 1 At Sequence 2"): an edit
    -- of one changes them all. The console hands out the same cue objects for them.
    function Seq.sharing(ctx, seq)
        local out, first = { seq }, seq.h and Obj.first(seq.h)
        local address = first and Obj.addr(first)
        for _, h in ipairs(address and Obj.children(Seq.pool(ctx)) or {}) do
            local theirs = Obj.no(h) ~= seq.no and Obj.first(h)
            if theirs and Obj.addr(theirs) == address then out[#out + 1] = { no = Obj.no(h), h = h, name = Obj.name(h) } end
            ctx:work(1)
        end
        return out
    end
end

do
    Cue.TIMES = {
        { "fade_in", "CueInFade" }, { "fade_out", "CueOutFade" },
        { "delay_in", "CueInDelay" }, { "delay_out", "CueOutDelay" },
        { "snap_delay", "SnapDelay" },
    }
    -- What says how values track. Release: nothing from earlier cues tracks into this one. Break:
    -- later changes of earlier cues do not get past it. Allow duplicates: several parts can hold
    -- the same attribute of a fixture.
    Cue.FLAGS = { { "release", "Release" }, { "break", "Break" }, { "assert", "Assert" }, { "allow_duplicates", "AllowDuplicates" } }

    function Cue.address(seq, k, part)
        local s = "Sequence " .. seq.no .. " Cue " .. cueText(k)
        if part then s = s .. " Part " .. part end
        return s
    end

    function Cue.find(seq, k)
        for _, c in ipairs(Seq.cues(seq)) do
            if c.k == k then return c.h end
        end
        return nil
    end

    function Cue.need(seq, k)
        local h = Cue.find(seq, k)
        if h then return h end
        -- With k and without a fingerprint, so the client forgets what it has read of this cue.
        fail("not_found", "Sequence " .. seq.no .. " has no cue " .. cueText(k) .. ".", { result = { sequence = seq.no, k = k } })
    end

    function Cue.parts(h)
        local out = {}
        for i, p in ipairs(Obj.children(h)) do
            out[#out + 1] = { no = tonumber(Obj.get(p, "Part")) or (i - 1), h = p }
        end
        table.sort(out, function(a, b) return a.no < b.no end)
        return out
    end

    function Cue.part(h, no)
        for _, p in ipairs(Cue.parts(h)) do
            if p.no == no then return p.h end
        end
        return nil
    end

    -- The name of a cue or a part, nil when it has none. The console then calls it "Cue 2" or
    -- "Part 0". Somebody can also have typed that, and it shows the difference: Cue 2 'Cue 2'.
    function Cue.name(h)
        local name = Obj.name(h)
        if name == "[]" then return nil end -- for a moment after a name was taken away, see Edit.text
        if not name or not (name:match("^Cue [%d.]+$") or name:match("^Part %d+$")) then return name end
        return Obj.shown(h, "Name"):find("'", 1, true) and name or nil
    end

    -- The name that somebody gave to a cue or part, "" when nobody did. A cue without one goes by the
    -- presets that are in it, "[Full/Red]", and the console changes that together with its values. It
    -- takes every name in brackets for such a one.
    function Cue.given(name) return name and not name:match("^%[.*%]$") and name or "" end

    -- A property that is only set for some cues, as its text, or nil when it is not set. What a cue only
    -- shows because it is the first one of the sequence (Release) is not set.
    function Cue.flag(h, name)
        local text
        if name == "Break" then text = Obj.shown(h, name) else text = Obj.text(h, name) end -- "Filter 1 'All'"
        return text ~= "" and text or nil
    end

    -- Name, trigger, and the timing and command of each part, and how the values track.
    function Cue.props(h)
        local t = {
            name = Cue.name(h),
            trigger_type = Obj.text(h, "TrigType"),
            trigger_time = Obj.time(h, "TrigTime"),
            parts = Json.array({}),
        }
        for _, pair in ipairs(Cue.FLAGS) do t[pair[1]] = Cue.flag(h, pair[2]) end
        for _, p in ipairs(Cue.parts(h)) do
            local q = { part = p.no, name = Cue.name(p.h), tracking_distance = Cue.flag(p.h, "TrackingDistance") }
            for _, pair in ipairs(Cue.TIMES) do
                local v = Obj.time(p.h, pair[2])
                if type(v) == "number" then
                    q[pair[1]] = v
                elseif v then
                    -- It follows another time: an out fade of "CueTiming" is the in fade.
                    q.linked = q.linked or {}
                    q.linked[pair[1]] = v
                end
            end
            local c = Obj.text(p.h, "Command")
            if c and c ~= "" then q.command = c end
            t.parts[#t.parts + 1] = q
        end
        return t
    end

    local OWN = { yes = true, ["true"] = true, ["1"] = true, no = false, ["false"] = false, ["0"] = false }

    -- Whether the console says that a part holds values, or nil when it does not say.
    function Cue.ownData(part) return OWN[lower(Obj.text(part, "OwnDataPresent") or "")] end

    -- The values stored in a cue, per part: { no, rows = { [channel] = value }, count, own, readable }
    function Cue.values(ctx, h)
        local out = {}
        for _, p in ipairs(Cue.parts(h)) do
            local t = { no = p.no, h = p.h, rows = {}, own = Cue.ownData(p.h) }
            local ok, data = false, nil
            if Obj.alive(p.h) then
                ok, data = pcall(function() return GetPresetData(p.h, false, false) end)
            end
            if ok and type(data) == "table" then
                for key, d in pairs(data) do
                    if type(key) == "number" and type(d) == "table" then Value.read(t.rows, tonumber(d.ui_channel_index) or key, d) end
                end
            end
            t.count = countKeys(t.rows)
            -- No values is only an answer when the console says so. It can also have some and not
            -- hand them out.
            t.readable = t.count > 0 or t.own == false or (t.own == nil and ok and type(data) == "table")
            out[#out + 1] = t
            ctx:work(20 + t.count)
        end
        return out
    end

    function Cue.count(parts)
        local n = 0
        for _, p in ipairs(parts) do n = n + p.count end
        return n
    end

    -- Whether two cues hold the same values and presets, whatever the details are.
    function Cue.sameValues(a, b)
        local rows, n = {}, 0
        for _, p in ipairs(a) do for ui, v in pairs(p.rows) do rows[p.no .. " " .. ui] = v end end
        for _, p in ipairs(b) do
            for ui, v in pairs(p.rows) do
                if not Value.stored(v, rows[p.no .. " " .. ui]) then return false end
                n = n + 1
            end
        end
        return n == countKeys(rows)
    end

    -- Two fingerprints of a cue: one for names, timing, trigger and commands, one for values.
    function Cue.propsPrint(props)
        local function given(t)
            local out = {}
            for key, v in pairs(t) do out[key] = v end
            out.name = Cue.given(t.name)
            return out
        end
        local all, hash = given(props), Hash.new()
        all.parts = Json.array({})
        for i, p in ipairs(props.parts) do all.parts[i] = given(p) end
        Hash.add(hash, Json.encode(all))
        return Hash.text(hash)
    end

    -- MA3 works out Color1 and the like for values that come from a preset, and does so again for every cue that is linked to
    -- one that was touched. That is no change of the cue.
    function Cue.workedOut(ctx, ui, v)
        return v.link ~= nil and (Channel.info(ctx, math.floor(ui)).attribute or ""):find("^Color%d+$") ~= nil
    end

    function Cue.valuesPrint(ctx, parts)
        local hash = Hash.new()
        for _, p in ipairs(parts) do
            if p.recipes == nil and p.h then p.recipes = Cue.recipes(ctx, p.h) or false end
            Hash.add(hash, "part " .. p.no .. (p.own and " own" or "") .. (p.readable and "" or " unreadable")
                .. (p.recipes and " " .. p.recipes or "") .. "\n")
            for _, ui in ipairs(sortedKeys(p.rows)) do
                if not Cue.workedOut(ctx, ui, p.rows[ui]) then Hash.add(hash, ui .. " " .. Value.canon(p.rows[ui]) .. "\n") end
                ctx:work(1)
            end
        end
        return Hash.text(hash)
    end

    -- Everything about a cue at this moment.
    function Cue.snapshot(ctx, h)
        local props, parts = Cue.props(h), Cue.values(ctx, h)
        local readable = true
        for _, p in ipairs(parts) do readable = readable and p.readable end
        return {
            props = props, parts = parts, count = Cue.count(parts), readable = readable,
            print = { props = Cue.propsPrint(props), values = Cue.valuesPrint(ctx, parts) },
        }
    end

    -- What the change log keeps of a snapshot.
    function Cue.record(snap)
        if not snap then return nil end
        return { props = snap.props, left = snap.left, values = snap.count, print = snap.print, unreadable = not snap.readable or nil }
    end

    function Cue.rowsOf(snap, part)
        for _, p in ipairs(snap and snap.parts or {}) do
            if p.no == part then return p.rows end
        end
        return {}
    end

    -- The number of the first part of a cue. That is 0, unless somebody deleted that part.
    function Cue.first(snap) return snap and snap.parts[1] and snap.parts[1].no or 0 end

    -- Stops when the cue is not what the client last read.
    --   snap: the cue now, nil when there is none
    --   seen: fingerprints that the client remembers for this cue number, by sequence number
    --   what: "values" or "props";  soft: return the problem instead of stopping
    -- Second result: whether the client knows what is in the cue now, also with an override.
    function Cue.guard(seq, k, snap, seen, override, what, soft)
        local where = "ue " .. cueText(k) .. " in sequence " .. seq.no
        local problem
        seen = type(seen) == "table" and seen[tostring(seq.no)] or nil
        if not snap then
            if type(seen) == "table" and seen.props then
                problem = { code = "changed", message = "Somebody deleted c" .. where .. " since you last read it. It was not created again. "
                    .. "Read the sequence again (ma3_get_sequence_overview) and check that your edit still makes sense; override=True goes on anyway." }
            end
        elseif what == "values" and not snap.readable then
            problem = { code = "unreadable", message = "The console says that c" .. where .. " holds values but does not hand them out, so I cannot tell what is in it "
                .. "and whether somebody changed it. It was not touched. override=True goes on anyway." }
        elseif type(seen) ~= "table" or not seen.props or (what == "values" and not seen.values) then
            problem = { code = "not_read", message = "C" .. where .. " exists and you have not read "
                .. (what == "values" and "its values" or "it") .. " yet, so you cannot know what is in it now. It was not touched. Read it first ("
                .. (what == "values" and "ma3_get_cue_values" or "ma3_get_cue_contents")
                .. "), then repeat the call; override=True skips this check." }
        else
            local changed = {}
            if seen.props ~= snap.print.props then changed[#changed + 1] = "name, timing, trigger or command" end
            if what == "values" and seen.values ~= snap.print.values then changed[#changed + 1] = "stored values" end
            if #changed > 0 then
                problem = { code = "changed", message = "Somebody changed c" .. where .. " since you last read it ("
                    .. table.concat(changed, " and ") .. "). It was not touched. "
                    .. "Read it again and check that your edit still makes sense; override=True goes on anyway." }
            end
        end
        if problem and not override and not soft then fail(problem.code, problem.message) end
        return not override and problem or nil, problem == nil or snap == nil
    end

    -- Stops when somebody changed the cue while this request was being prepared.
    --   snap: what it was, nil when there was no such cue;  what: "props" leaves out the values
    function Cue.unchanged(ctx, seq, k, snap, what)
        local h = Cue.find(seq, k)
        local same = not h and not snap
        if h and snap then
            same = Cue.propsPrint(Cue.props(h)) == snap.print.props
                and (what == "props" or Cue.valuesPrint(ctx, Cue.values(ctx, h)) == snap.print.values)
        end
        if not same then
            fail("changed", "Somebody changed cue " .. cueText(k) .. " in sequence " .. seq.no .. " just now, while I was preparing this. "
                .. "It was not touched. Read it again before you go on.")
        end
    end
end


-- =============================================================================
-- HOW CUES LOOK, AND WHAT AN EDIT CHANGES ABOUT IT
-- =============================================================================

-- A cue looks like its own values and those that track into it from earlier cues. A Book is a
-- sequence written down for that question, with a page for each cue: as it is, or as an edit
-- would leave it. Comparing two of them tells which cues an edit changes.
--   page: { k, release, breaks, duplicates, parts = { { no, rows, upto } } }, cues and parts in
--         ascending order
--     release:    nothing from earlier cues tracks into this one
--     breaks:     edits of earlier cues do not get past this one, see Book.apply. As the console
--                 shows it: "Filter 1 'All'"
--     duplicates: several parts can hold the same channel. The highest one counts
--     upto:       number of the last cue that the values of the part track into, nil for no limit
-- Pages are read when they are needed, and never changed: an edit puts a new page into a new book.
-- So a page or a value that is in both books is known to be the same.
--
-- Some questions have a "way", a table with
--   plain: tracking distances do not count
--   round: the sequence went from its last cue to the first one, which did not release
--   part:  only the parts with this number count
local Book = {}
do
    local PLAIN, ROUND = { plain = true }, { round = true }
    local RELEASE = { steps = {}, release = true }

    -- Stands for something that nobody knows. It looks different from everything but itself.
    function Book.unknown() return { steps = {}, unknown = true } end

    -- Whether two values look the same. Both can be nil.
    local function same(a, b)
        if a == b then return true end
        if not a or not b or a.unknown or b.unknown then return false end
        return Value.looksSame(a, b)
    end
    Book.same = same

    -- Tracking Distance of a part of cue k: a cue number, or "Δ +2.5" for so much more than its own
    -- number. Up to and with that cue its values track, and then the value from before them comes
    -- back. The second result is a text that cannot be read.
    local function limit(text, k)
        if not text then return nil end
        local before, n = trim(text):match("^(.-)(%d+%.?%d*)$")
        if not n then return nil, text end
        return math.floor(tonumber(n) * 1000 + 0.5) + (before:find("[^+ ]") and k or 0)
    end

    -- A page from parts as Cue.values returns them.
    --   flags: { release, breaks, duplicates, [part number] = tracking distance }
    function Book.page(k, values, flags)
        local page = { k = k, parts = {}, release = flags.release or false, breaks = flags.breaks, duplicates = flags.duplicates or false }
        local first -- where the part ends that ends first
        for i, p in ipairs(values) do
            local rows = p.rows
            -- Which channels it has is unknown, so there is one that no other cue has.
            if not p.readable then rows = { [-(k * 1000 + p.no + 1)] = Book.unknown() } end
            local upto, strange = limit(flags[p.no], k)
            page.parts[i] = { no = p.no, rows = rows, count = countKeys(rows), upto = upto, strange = strange, readable = p.readable }
            if upto and upto >= k then first = math.min(upto, first or upto) end
        end
        -- A number in front of the cue counts for nothing. MA3 lets such a part end with the one that ends first.
        for _, p in ipairs(page.parts) do if p.upto and p.upto < k then p.upto = first end end
        return page
    end

    -- The parts of a page. book.notes tells what came up: { strange, unreadable }
    local function partsOf(ctx, book, page)
        if not page.parts then
            local values, flags = Cue.values(ctx, page.h), {}
            for _, p in ipairs(values) do flags[p.no] = Cue.flag(p.h, "TrackingDistance") end
            page.parts = Book.page(page.k, values, flags).parts
        end
        if not page.noted then
            page.noted = true
            for _, p in ipairs(page.parts) do
                if p.strange then book.notes.strange = page.k end
                if not p.readable then book.notes.unreadable = page.k end
            end
        end
        return page.parts
    end

    function Book.open(ctx, seq)
        local book = { tracks = Seq.tracks(seq), wraps = Seq.wraps(seq), first = Seq.releasesFirst(seq), pages = {}, notes = {} }
        for i, c in ipairs(Seq.cues(seq)) do
            book.pages[i] = { k = c.k, h = c.h, release = Cue.flag(c.h, "Release") ~= nil, breaks = Cue.flag(c.h, "Break"),
                duplicates = Cue.flag(c.h, "AllowDuplicates") ~= nil }
            ctx:work(1)
        end
        return book
    end

    function Book.find(book, k)
        for _, page in ipairs(book.pages) do
            if page.k == k then return page end
        end
        return nil
    end

    -- The page behind cue k, or nil.
    function Book.after(book, k)
        for _, page in ipairs(book.pages) do
            if page.k > k then return page end
        end
        return nil
    end

    -- A new book with another page for cue k, or without one.
    function Book.with(book, k, page)
        local pages = {}
        for _, old in ipairs(book.pages) do
            if old.k > k and page then pages[#pages + 1], page = page, nil end
            if old.k ~= k then pages[#pages + 1] = old end
        end
        if page then pages[#pages + 1] = page end
        return { tracks = book.tracks, wraps = book.wraps, first = book.first, notes = book.notes, pages = pages }
    end

    -- Whether nothing from before this page tracks into it.
    local function stops(book, page) return not book.tracks or page.release end

    local function push(state, ui, entry)
        -- Without a limit nothing below this value can be seen again.
        if not entry.upto or not state[ui] then state[ui] = { entry } else table.insert(state[ui], entry) end
    end

    -- Whether a part counts for this way.
    local function counts(p, way) return not way or not way.part or way.part == p.no end

    -- Adds the values of a page to a state: { [channel] = { { v, k, part, rows, upto }, ... } }, the
    -- newest one last.   channels: only these, nil for all;  rows: everything in that part
    local function add(ctx, book, page, state, channels, way)
        for _, p in ipairs(partsOf(ctx, book, page)) do
            local n, upto = 0, not (way and way.plain) and p.upto or nil
            local function one(ui, v) push(state, ui, { v = v, k = page.k, part = p.no, rows = p.rows, upto = upto }) end
            if not counts(p, way) then
                n = 0
            elseif channels then
                for ui in pairs(channels) do
                    local v = p.rows[ui]
                    n = n + 1
                    if v then one(ui, v) end
                end
            else
                for ui, v in pairs(p.rows) do n = n + 1 one(ui, v) end
            end
            ctx:work(n // 4 + 1)
        end
    end

    -- The value that a channel has in cue k: { v, k, part }, or nil. A release ends what was there.
    --   raw:  a release that is still in force counts as a value
    --   open: nothing was released before, see stateAt. When the distance of all values is over, the one
    --         that was seen last stays then. What is left from the last round does not come back
    local function visible(list, k, raw, open)
        local found
        for i = list and #list or 0, 1, -1 do
            local e = list[i]
            if e.k == k or not e.upto or e.upto >= k then
                if not (e.old and i < #list) then found = e end
                break
            elseif open and not (found and found.upto >= e.upto) then
                found = e
            end
        end
        return found and (raw or not found.v.release) and found or nil
    end

    -- The state in cue k, and whether it is open: the first cue does not release, and no other one did
    -- since. Only reads as many cues as it needs.
    local function stateAt(ctx, book, k, channels, way)
        local pages, at, open, openBefore = book.pages, 0, not book.first, true
        while pages[at + 1] and pages[at + 1].k <= k do at = at + 1 end
        local path = {} -- the pages that count, from the newest to the oldest
        local need = nil
        if channels then
            need = {}
            for ui in pairs(channels) do need[ui] = true end
        end
        local function take(i, old)
            path[#path + 1] = { i = i, old = old }
            if need then
                for _, p in ipairs(partsOf(ctx, book, pages[i])) do
                    -- With a limit there can be something else behind it.
                    if counts(p, way) and (way and way.plain or not p.upto) then
                        if countKeys(need) < p.count then
                            for ui in pairs(need) do if p.rows[ui] then need[ui] = nil end end
                        else
                            for ui in pairs(p.rows) do need[ui] = nil end
                        end
                    end
                end
            end
            local stop = stops(book, pages[i])
            if stop and old then openBefore = false elseif stop then open = false end
            return stop or (need ~= nil and next(need) == nil)
        end
        -- Without tracking only the cue itself counts.
        local ended = not book.tracks and not (pages[at] and pages[at].k == k)
        for i = at, 1, -1 do ended = ended or take(i, false) end
        if not ended and way and way.round then
            for i = #pages, at + 1, -1 do if take(i, true) then break end end
        end
        local state, passed = {}, {}
        for j = #path, 1, -1 do
            if path[j].old then add(ctx, book, pages[path[j].i], passed, channels, way) end
        end
        for ui, list in pairs(passed) do -- of the last round, what still counted in the last cue
            local e = visible(list, pages[#pages].k, true, openBefore)
            if e then state[ui] = { { v = e.v, k = e.k, part = e.part, rows = e.rows, old = true } } end
        end
        for j = #path, 1, -1 do
            if not path[j].old then add(ctx, book, pages[path[j].i], state, channels, way) end
        end
        return state, open
    end

    -- What cue k looks like: { [channel] = { v, k, part, rows } } with the cue and part that a value comes
    -- from.   channels: only these, nil for all;  raw: with releases, see visible
    function Book.look(ctx, book, k, channels, way, raw)
        local out, state, open = {}, stateAt(ctx, book, k, channels, way)
        for ui, list in pairs(state) do out[ui] = visible(list, k, raw, open) end
        return out
    end

    local function newPart(p, rows)
        return { no = p.no, rows = rows, count = countKeys(rows), upto = p.upto, strange = p.strange, readable = p.readable ~= false }
    end

    -- A page like another one, with other parts.
    local function newPage(k, old, parts)
        old = old or {}
        return { k = k, release = old.release or false, breaks = old.breaks, duplicates = old.duplicates or false, parts = parts }
    end

    -- The values of the first part of cue k, where the console puts what it writes by itself:
    -- { [channel] = value }
    function Book.rows(ctx, book, k)
        local page = Book.find(book, k)
        local p = page and partsOf(ctx, book, page)[1]
        return p and p.rows or {}
    end

    -- The rows of another part of a cue after a store. Unless duplicates are allowed, the console takes out
    -- what the part that was stored to has as well, stored now or before. The other half of a channel goes
    -- along with one that is linked to a preset. The trap: when some channels leave the part completely,
    -- single halves of others stay in it this time, and when it is a higher part they win on stage.
    --   mine: what is in the part that was stored to now
    local function besides(theirs, mine)
        local gone, whole, out = {}, false, {}
        for ui in pairs(theirs) do
            local half = Value.otherHalf(ui)
            if mine[ui] or (mine[half] and theirs[half] and theirs[half].link) then gone[ui] = true end
        end
        for ui in pairs(gone) do
            local half = Value.otherHalf(ui)
            whole = whole or not theirs[half] or gone[half] ~= nil
        end
        for ui, v in pairs(theirs) do
            local half = Value.otherHalf(ui)
            if not gone[ui] or (whole and theirs[half] and not gone[half]) then out[ui] = v end
        end
        return out
    end

    -- A new book in which these channels are not in that part any more.   channels: a set
    function Book.removed(ctx, book, k, channels)
        local old, parts, mine = Book.find(book, k), {}, {}
        for i, p in ipairs(old and partsOf(ctx, book, old) or {}) do
            if i == 1 then for ui, v in pairs(p.rows) do if not channels[ui] then mine[ui] = v end end end
            parts[i] = newPart(p, i == 1 and mine or old.duplicates and p.rows or besides(p.rows, mine))
            ctx:work(p.count // 4)
        end
        if not old then return book end
        local page = newPage(k, old, parts)
        page.edited = parts[1] and parts[1].no
        return Book.with(book, k, page)
    end

    -- The page of cue k after a store to one of its parts.   rows: { [channel] = value }
    --   page.edited: number of the part that an edit is about, nil for the cue as a whole
    --   page.taken:  what the store takes out of that part without a word, see noticed
    function Book.stored(ctx, book, k, no, mode, rows)
        local old, parts, taken, mine, at = Book.find(book, k), {}, {}, {}, nil
        local now = old and partsOf(ctx, book, old) or {}
        for i, p in ipairs(now) do
            if p.no == no then
                at = i
                local gone = mode == "overwrite" and p.rows or Channel.displaced(ctx, p.rows, rows)
                for ui, v in pairs(p.rows) do if not gone[ui] then mine[ui] = v elseif not rows[ui] then taken[ui] = true end end
            end
        end
        for ui, v in pairs(rows) do mine[ui] = v end
        for i, p in ipairs(now) do
            if i == at then
                parts[#parts + 1] = newPart(p, mine)
            else
                if not at and p.no > no then
                    at = 0
                    parts[#parts + 1] = newPart({ no = no }, mine)
                end
                parts[#parts + 1] = old.duplicates and p or newPart(p, besides(p.rows, mine))
            end
            ctx:work(p.count // 4)
        end
        if not at then parts[#parts + 1] = newPart({ no = no }, mine) end
        local page = newPage(k, old, parts)
        page.edited, page.taken = no, taken
        return page
    end

    -- The console takes care that some cues behind an edited one go on looking as they did: with Cue Only
    -- the next cue, and always those with a tracking break. It writes values into them, see keep. The
    -- rules are measured, with both halves of a channel (see Value) and two parts in all combinations.
    -- They are no good when the halves of a channel are in different parts: then it sees only one of them.

    -- Whether two values are the same for the console: the same number from another preset is not. Both can be nil.
    local function equal(a, b)
        if a == b then return true end
        return a ~= nil and b ~= nil and not a.unknown and not b.unknown and Value.stored(a, b)
    end

    -- The channels that the console thinks of then, as a set: both halves of each one that is another one in
    -- the edited part now, as far as the part has them now or had them before. What a store takes out of the
    -- part without a word (page.taken) does not count.
    function Book.noticed(ctx, before, after, k)
        local own, changed, out = {}, {}, {}
        local page = Book.find(after, k)
        local taken, way = page and page.taken or {}, { part = page and page.edited }
        for i, book in ipairs({ before, after }) do
            own[i] = {}
            local there = Book.find(book, k)
            for _, p in ipairs(there and partsOf(ctx, book, there) or {}) do
                if counts(p, way) then for ui, v in pairs(p.rows) do own[i][ui] = v end end -- the highest part counts
                ctx:work(p.count // 4)
            end
        end
        for ui, v in pairs(own[1]) do if not equal(v, own[2][ui]) then changed[math.floor(ui)] = true end end
        for ui in pairs(own[2]) do if not own[1][ui] then changed[math.floor(ui)] = true end end
        for _, rows in ipairs(own) do
            for ui in pairs(rows) do if changed[math.floor(ui)] and (own[2][ui] or not taken[ui]) then out[ui] = true end end
        end
        return out
    end

    -- Both halves of these channels, as a set.
    local function bothHalves(channels)
        local out = {}
        for ui in pairs(channels) do
            local c = math.floor(ui)
            out[c], out[c + Value.RELATIVE] = true, true
        end
        return out
    end

    -- What the console takes for the old look of a channel: { [channel] = value } for both of its halves. When
    -- they come from different parts it only sees one of the two: the part that has the absolute value, or, for
    -- a cue that has the other half already, the relative value.
    --   old: the look, see Book.look;  c: the channel;  beside: whether it is for such a cue
    local function seen(old, c, beside)
        local r = c + Value.RELATIVE
        local a, b = old[c], old[r]
        if a and b and a.part ~= b.part then
            return { [c] = not beside and a.v or nil, [r] = beside and b.v or not beside and a.rows[r] or nil }
        end
        return { [c] = a and a.v, [r] = b and b.v }
    end

    -- Those of the channels for which something else tracks into a cue now. The console compares what it took for
    -- the old look with what the edited part alone makes of it.
    local function differing(channels, old, new)
        local out = {}
        for ui in pairs(channels) do
            local c = math.floor(ui)
            local r, was = c + Value.RELATIVE, seen(old, c, false)
            if not equal(was[c], new[c] and new[c].v) or not equal(was[r], new[r] and new[r].v) then out[ui] = true end
        end
        return out
    end

    -- The book with what the console writes into a page because of an edit, always into the first part:
    --   * when neither half of a channel is there already: everything that tracked in before, and a release
    --     for what is new
    --   * when one half is there: the other one, if the edited part has or had that; a release when it is
    --     new. But nothing when nothing at all tracked in before
    --   channels: see differing;  old: see seen
    --   tracked:  what tracked into the page before the edit, with releases, see Book.look
    --   has:      what is there already: in this page, and in the cues that are in between, as a set
    --   protects: function(channel) that tells whether the page protects it
    local function keep(ctx, book, page, channels, old, tracked, has, protects)
        local parts, rows, more = partsOf(ctx, book, page), {}, false
        local own = parts[1] and parts[1].rows or {}
        for c in pairs(bothHalves(channels)) do
            local r = c + Value.RELATIVE
            if c % 1 == 0 and not (has[c] and has[r]) and protects(c) then
                local none, nothing = not (has[c] or has[r]), not (tracked[c] or tracked[r])
                local was = seen(old, c, own[c] ~= nil or own[r] ~= nil)
                for _, ui in ipairs({ c, r }) do
                    if not has[ui] and ((none and was[ui]) or (channels[ui] and (none or not nothing))) then
                        rows[ui], more = was[ui] or RELEASE, true
                    end
                end
            end
        end
        if not more then return book end
        for ui, v in pairs(own) do rows[ui] = v end
        local list = { newPart(parts[1] or { no = 0 }, rows) }
        for i = 2, #parts do list[i] = parts[i] end
        return Book.with(book, page.k, newPage(page.k, page, list))
    end

    -- Adds what a page has itself to a set.   first: { [channel] = number of the first page that had one half }
    local function addOwn(ctx, book, page, channels, set, first, way)
        for _, p in ipairs(partsOf(ctx, book, page)) do
            for ui in pairs(channels) do
                if p.rows[ui] and counts(p, way) then
                    set[ui] = true
                    local c = math.floor(ui)
                    if first then first[c] = first[c] or page.k end
                end
            end
            ctx:work(p.count // 4)
        end
    end

    local function complete(channels, has)
        for ui in pairs(channels) do if not has[ui] then return false end end
        return true
    end

    -- How far the console looks for an edit of cue k: up to the last cue with a tracking break, or up to a
    -- Release cue in front of that. nil when no cue behind it has a tracking break.
    local function reach(book, k)
        local last, stop
        for _, page in ipairs(book.tracks and book.pages or {}) do
            if page.k > k then
                if page.breaks then last = stop or page.k end
                if page.release then stop = stop or page.k end
            end
        end
        return last
    end

    -- The book after an edit of cue k with Cue Only: with what the console writes into the cue behind it.
    function Book.cueOnly(ctx, before, after, k)
        local page, edited = Book.after(after, k), Book.find(after, k)
        if not page or stops(after, page) then return after end
        local channels, has = Book.noticed(ctx, before, after, k), {}
        if next(channels) == nil then return after end
        local both, empty = bothHalves(channels), newPage(page.k, page, {})
        -- What tracks in, without what it has itself.
        local tracked = Book.look(ctx, Book.with(before, page.k, empty), page.k, both, nil, true)
        channels = differing(channels, tracked, Book.look(ctx, Book.with(after, page.k, empty), page.k, both, { part = edited and edited.edited }, true))
        addOwn(ctx, after, page, both, has)
        return keep(ctx, after, page, channels, Book.look(ctx, before, page.k, both, nil, true), tracked, has, function() return true end)
    end

    -- What a tracking break protects: { attributes, fixtures }, both as sets and nil for all of them.
    -- nil when that depends on rules that the console works out itself.
    --   text: "Filter 1 'All'" or "World 2 'Stage'", see Cue.flag
    local function protects(ctx, text)
        local kind, no = tostring(text):match("^(%a+) (%d+)")
        local pools, h = Obj.parent(Seq.pool(ctx)), nil
        for _, o in ipairs(pools and Obj.children(Obj.field(pools, kind == "World" and "Worlds" or "Filters")) or {}) do
            if Obj.no(o) == tonumber(no) then h = o break end
        end
        if not h or lower(Obj.text(h, "HasDynamicFilterRules") or "") == "yes" then return nil end
        local out, attributes, fixtures = {}, Obj.get(h, "Attributes"), Obj.get(h, "SelectionData")
        if type(attributes) == "table" and next(attributes) ~= nil then
            out.attributes = {}
            for _, a in ipairs(attributes) do if a.name then out.attributes[lower(a.name)] = true end end
        end
        if type(fixtures) == "table" and next(fixtures) ~= nil then
            local set = {}
            for _, f in ipairs(fixtures) do if tonumber(f.sf_index) then set[tonumber(f.sf_index)] = true end end
            out.fixtures = Fixture.family(ctx, set)
        end
        return out
    end

    -- Whether the tracking break of a page protects this channel. When nobody can tell it does not
    -- count, because then the edit goes further.
    local function covered(ctx, book, page, ui)
        ctx.breaks = ctx.breaks or {}
        local what = ctx.breaks[page.breaks]
        if what == nil then
            what = protects(ctx, page.breaks) or false
            ctx.breaks[page.breaks] = what
        end
        if not what then
            book.notes.unclear = page.k
            return false
        end
        if ui < 0 then return true end
        local c = Channel.info(ctx, ui)
        return (not what.attributes or what.attributes[lower(c.attribute)] or false) and (not what.fixtures or what.fixtures[c.sf] or false)
    end

    -- The book after one step of an edit, see Stage, with what the console writes into the cues behind it
    -- when there is a tracking break. It does not think of tracking distances then.
    --   * into each cue with a tracking break, as far as that covers the channel
    --   * otherwise into the first cue that has one half of a channel, when no cue has the other one: the
    --     other half, if the edited part has it. A Release cue can get that too, although nothing tracks in
    -- After copying a part (step.silent) it writes nothing.
    function Book.apply(ctx, book, step)
        if not step.edit then return book end
        local after = step.edit(book)
        local last = not step.silent and reach(after, step.k)
        local channels = last and Book.noticed(ctx, book, after, step.k) or {}
        if next(channels) == nil then return after end
        local both, has, first, mine = bothHalves(channels), {}, {}, {}
        local pages, edited = after.pages, Book.find(after, step.k)
        local way = { plain = true, part = edited and edited.edited }
        local old = Book.look(ctx, book, step.k, both, PLAIN, true)
        channels = differing(channels, old, Book.look(ctx, after, step.k, both, way, true))
        if edited then addOwn(ctx, after, edited, channels, mine, nil, way) end
        local function write(page, what, protects)
            local now = keep(ctx, after, page, what, old, old, has, protects)
            if now ~= after then Book.find(now, page.k).written = true end
            after = now
        end
        for _, page in ipairs(pages) do
            if page.k > step.k and page.k <= last then
                addOwn(ctx, after, page, both, has, first)
                if page.breaks and not page.release then
                    write(page, channels, function(c) return covered(ctx, book, page, c) end)
                    addOwn(ctx, after, Book.find(after, page.k), both, has)
                end
                if complete(channels, has) then return after end
            end
        end
        local more = {}
        for ui in pairs(mine) do
            local n = not has[ui] and first[math.floor(ui)]
            if n then
                more[n] = more[n] or {}
                more[n][ui] = true
            end
        end
        for n, what in pairs(more) do write(Book.find(after, n), what, function() return true end) end
        return after
    end

    -- Numbers of the cues into which the console can write something because of a tracking break when cue k
    -- changes, see Book.apply.   channels: see Book.noticed
    function Book.breaksBehind(ctx, book, k, channels)
        local out, has, first, last = {}, {}, {}, reach(book, k)
        local both, wanted = bothHalves(channels), {}
        for _, page in ipairs(last and book.pages or {}) do
            if page.k > k and page.k <= last then
                addOwn(ctx, book, page, both, has, first)
                if complete(channels, has) then break end
                if page.breaks and not page.release then wanted[page.k] = true end
            end
        end
        for ui in pairs(channels) do
            local n = not has[ui] and first[math.floor(ui)]
            if n then wanted[n] = true end
        end
        for _, page in ipairs(book.pages) do if wanted[page.k] then out[#out + 1] = page.k end end
        return out
    end

    -- Whether a value that is in cue k now and was not before can come from the console: that only writes
    -- releases, and values that this channel had in this cue or an earlier one.
    function Book.had(ctx, before, k, ui, v)
        if v.release then return true end
        ctx:work(1)
        for i = #before.pages, 1, -1 do
            local page = before.pages[i]
            for _, p in ipairs(page.k <= k and partsOf(ctx, before, page) or {}) do
                if same(p.rows[ui], v) then return true end
            end
        end
        return false
    end

    -- The pages of two books side by side: { { k, before, after }, ... }
    local function pairsOf(before, after)
        local byNumber, out = {}, {}
        for i, book in ipairs({ before, after }) do
            for _, page in ipairs(book.pages) do
                local e = byNumber[page.k]
                if not e then
                    e = { k = page.k }
                    byNumber[page.k], out[#out + 1] = e, e
                end
                e[i == 1 and "before" or "after"] = page
            end
        end
        table.sort(out, function(a, b) return a.k < b.k end)
        return out
    end

    -- The channels that an edit can change, and the number of the last cue with another page.
    function Book.changed(ctx, before, after)
        local out, last, everything = {}, 0, false
        local function compare(book, page, otherBook, other)
            local old = {}
            for _, p in ipairs(other and partsOf(ctx, otherBook, other) or {}) do old[p.no] = p end
            for _, p in ipairs(page and partsOf(ctx, book, page) or {}) do
                local o = old[p.no]
                for ui, v in pairs(p.rows) do
                    if not o or o.upto ~= p.upto or not same(v, o.rows[ui]) then out[ui] = true end
                end
                ctx:work(p.count)
            end
        end
        for _, e in ipairs(pairsOf(before, after)) do
            if e.before ~= e.after then
                last = e.k
                compare(before, e.before, after, e.after)
                compare(after, e.after, before, e.before)
                -- What stops here or does not stop any more can be anything.
                if (e.before and e.before.release or false) ~= (e.after and e.after.release or false) then everything = true end
            end
        end
        -- With another last cue, other tracking distances reach the first one.
        local a, b = before.pages[#before.pages], after.pages[#after.pages]
        local round = before.wraps and before.tracks and not before.first and (a and a.k) ~= (b and b.k)
        if everything or round then
            for _, e in ipairs(pairsOf(before, after)) do
                for _, p in ipairs(partsOf(ctx, before, e.before or e.after)) do
                    if everything or p.upto then
                        for ui in pairs(p.rows) do out[ui] = true end
                        ctx:work(p.count // 4)
                    end
                end
            end
        end
        return out, last
    end

    -- Which of these channels look different in cue k, as a set, and how many.
    function Book.differences(ctx, before, after, k, channels, way)
        local out, n = {}, 0
        if next(channels) == nil then return out, n end
        local a, b = Book.look(ctx, before, k, channels, way), Book.look(ctx, after, k, channels, way)
        for ui in pairs(channels) do
            if not same(a[ui] and a[ui].v, b[ui] and b[ui].v) then out[ui], n = true, n + 1 end
        end
        return out, n
    end

    -- How many values of cue k look different in the second book, and whether that takes until the
    -- sequence has gone round once.
    function Book.effect(ctx, before, after, k)
        local channels = Book.changed(ctx, before, after)
        local _, n = Book.differences(ctx, before, after, k, channels)
        if n > 0 or not (before.wraps and before.tracks and not before.first) then return n, false end
        _, n = Book.differences(ctx, before, after, k, channels, ROUND)
        return n, n > 0
    end

    -- The cues behind cue k that look different afterwards, for an answer. nil when there are none.
    -- Also returns the channels that are different somewhere, as a set.
    --   except: channels that do not count
    function Book.later(ctx, before, after, k, except)
        local changed, last = Book.changed(ctx, before, after)
        for ui in pairs(except or {}) do changed[ui] = nil end
        if next(changed) == nil then return nil, {} end
        local out, where = Json.array({}), {}
        local a, openA = stateAt(ctx, before, k, changed)
        local b, openB = stateAt(ctx, after, k, changed)
        for _, e in ipairs(pairsOf(before, after)) do
            if e.k > k then
                if e.before then
                    if stops(before, e.before) then a, openA = {}, false end
                    add(ctx, before, e.before, a, changed)
                end
                if e.after then
                    if stops(after, e.after) then b, openB = {}, false end
                    add(ctx, after, e.after, b, changed)
                end
                local different = false
                for ui in pairs(changed) do
                    local x, y = visible(a[ui], e.k, false, openA), visible(b[ui], e.k, false, openB)
                    if not same(x and x.v, y and y.v) then
                        different, where[ui] = true, true
                    elseif e.k >= last and #(a[ui] or {}) < 2 and #(b[ui] or {}) < 2 and not (a[ui] and a[ui][1].upto) and not (b[ui] and b[ui][1].upto) then
                        changed[ui] = nil -- from here on it is the same in both
                    end
                end
                if different and e.before and e.after then out[#out + 1] = cueText(e.k) end
                if next(changed) == nil then break end
            end
        end
        return #out > 0 and out or nil, where
    end
end


-- =============================================================================
-- THE STAGE
-- =============================================================================

-- Tells what an edit would change on stage right now. An edit is a list of steps that are done
-- one after the other:
--   k:       the cue that this step is about
--   touches: the step changes values or times of this cue, or deletes it, so it must not be the
--            running one
--   trigger: { type, time } that the cue has afterwards, false when it is deleted, nil when the
--            trigger stays as it is
--   edit:    function(book) that returns the book afterwards, see Book. nil when the values are
--            not known yet, or when they stay as they are
--   silent:  the console writes nothing into other cues because of it, see Book.apply
local Stage = {}
do
    -- Units of work that one frame can take without anybody noticing, see Ctx:work.
    local ONE_LOOK = 3 * FRAME_UNITS

    -- The sequence and all others with the same cues. They are looked up once per request.
    local function sharing(ctx, seq)
        if not seq.h then return { seq } end
        ctx.sharing = ctx.sharing or {}
        ctx.sharing[seq.no] = ctx.sharing[seq.no] or Seq.sharing(ctx, seq)
        return ctx.sharing[seq.no]
    end

    local function nameOf(seq, s)
        return "Sequence " .. s.no .. (s.no ~= seq.no and ", which has the same cues as sequence " .. seq.no .. "," or "")
    end

    local function nextCue(c)
        if c.k == Seq.OFF then return "the OffCue" end
        return "cue " .. cueText(c.k)
    end

    -- What changing this trigger does while the sequence is in cue "at", or nil.
    local function starts(seq, at, step, planned)
        local triggers = {}
        for k, trigger in pairs(planned or {}) do triggers[k] = trigger end
        triggers[step.k] = nil
        local now = Seq.goesOn(seq, at, triggers)
        triggers[step.k] = step.trigger
        local new = Seq.goesOn(seq, at, triggers)
        local stays = now and new and now.k == new.k
        if stays and lower(now.type) == lower(new.type) and Obj.sameTime(now.time, new.time) then return nil end
        local function trigger(c) return "(trigger " .. c.type .. (tonumber(c.time) and c.time > 0 and " " .. plain(c.time) or "") .. ")" end
        if new and lower(new.type) ~= "go" then
            return nextCue(new) .. (stays and " is next and would start by itself " or " would be next, and it starts by itself ") .. trigger(new)
        elseif now and lower(now.type) ~= "go" then
            return nextCue(now) .. " is next and starts by itself " .. trigger(now) .. ", which it would not do any more"
        end
        return nil
    end

    -- What these steps would do to the stage right now, as a sentence, or nil.
    --   more.planned: triggers of other cues that will exist by then, see Seq.goesOn
    --   more.done:    steps that will be done by then, in a dry run of several cues
    --   more.quick:   do not wait in case the sequence was started this very moment
    function Stage.effect(ctx, seq, steps, more)
        more = more or {}
        for i, s in ipairs(sharing(ctx, seq)) do
            local playing, current = Seq.playing(ctx, s, more.quick or i > 1)
            if playing then
                local head = nameOf(seq, s) .. " is running"
                if not current then return head .. ", and its current cue cannot be read" end
                head = head .. " in cue " .. cueText(current)
                for _, step in ipairs(steps) do
                    if step.k == current and step.touches then
                        return head .. (step.trigger == false and ", which is the cue you want to delete" or ", which is the cue you are changing")
                    end
                end
                local before = Book.open(ctx, s)
                for _, step in ipairs(more.done or {}) do before = Book.apply(ctx, before, step) end
                local after = before
                for _, step in ipairs(steps) do
                    if step.edit then
                        after = Book.apply(ctx, after, step)
                        local n, round = Book.effect(ctx, before, after, current)
                        if n > 0 then
                            return head .. ", where this " .. (after.notes.unclear and "could" or "would") .. " change " .. n .. (n == 1 and " value" or " values")
                                .. " by tracking" .. (round and " when the sequence has gone round once" or "")
                        end
                    end
                end
                local planned = {}
                for k, trigger in pairs(more.planned or {}) do planned[k] = trigger end
                for _, step in ipairs(steps) do
                    if step.trigger ~= nil then
                        local text = starts(s, current, step, planned)
                        if text then return head .. " and " .. text end
                        planned[step.k] = step.trigger
                    end
                end
            end
        end
        return nil
    end

    function Stage.stopIfLive(effect)
        if effect then
            fail("would_change_stage", effect .. ". This would change the stage output now, so it was not done, as allow_live=False asks for.")
        end
    end

    -- The operator goes on working while agents edit, so what an edit changes on stage does not stop it. The
    -- answer tells it once.
    function Stage.permit(ctx, effect, allowLive)
        if not allowLive then return Stage.stopIfLive(effect) end
        if effect and not ctx.toldLive then
            ctx.toldLive = true
            ctx:warn("The operator can see something of this on stage now. " .. effect .. ".")
        end
    end

    -- Why cue k cannot be deleted now, as a sentence, or nil: a sequence is in it.
    function Stage.holds(ctx, seq, k, quick)
        for i, s in ipairs(sharing(ctx, seq)) do
            local playing, current = Seq.playing(ctx, s, quick or i > 1)
            if playing and not current then return nameOf(seq, s) .. " is running, and its current cue cannot be read" end
            if playing and current == k then return nameOf(seq, s) .. " is running in cue " .. cueText(k) .. ", which is the cue that would be taken away" end
        end
        return nil
    end

    -- For what would take away the cue or the sequence that the operator is in. Nobody can allow that.
    function Stage.keep(held)
        if held then
            fail("would_change_stage", held .. ". Nothing was changed. Do the rest of the work first, and this when the sequence is in another cue or off.")
        end
    end

    -- In which cue each of the sequences is: { { seq, k }, ... }, k is false when it does not run.
    local function places(ctx, seq)
        local out = {}
        for i, s in ipairs(sharing(ctx, seq)) do
            local playing, k = Seq.playing(ctx, s, true)
            out[i] = { seq = s, k = playing and (k or 0) }
        end
        return out
    end

    -- Everything that the sentence of Stage.effect depends on, as a text to compare.
    local function position(ctx, seq)
        local out = {}
        for i, place in ipairs(places(ctx, seq)) do out[i] = tostring(place.k) .. " " .. Seq.position(place.seq) end
        for _, c in ipairs(Seq.cues(seq)) do out[#out + 1] = tostring(c.k) end
        return table.concat(out, ",")
    end

    -- The last look before a command. Everything has to be as this request knows it, and nothing
    -- may change on stage that nobody agreed to. The console waits from here on, so the command
    -- has to follow at once: with a pause in between somebody could still get in.
    --   watched: list of { k, snap, what }, see Cue.unchanged. watched.next is the number of the
    --            cue behind the first of them, or false for none, when that matters
    --   effect:  function(quick) that returns a sentence when this would change the stage now, see
    --            Stage.effect
    --   last:    function that stops when something else is not as it should be, or nil
    -- Returns where the sequence is, for Stage.moved.
    function Stage.ready(ctx, seq, watched, effect, allowLive, last)
        for _ = 1, 5 do
            local at, before = position(ctx, seq), ctx.total
            if effect and not (allowLive and ctx.toldLive) then Stage.permit(ctx, effect(), allowLive) end
            local short = ctx.total - before <= ONE_LOOK
            local still = ctx:hold(function()
                if not seq.h and Seq.find(ctx, seq.no) then
                    fail("changed", "Somebody created sequence " .. seq.no .. " just now, while I was preparing this. Nothing was stored in it. Look at it before you go on.",
                        { retry_safe = true })
                elseif seq.h and not Obj.alive(seq.h) then
                    fail("changed", "Somebody deleted sequence " .. seq.no .. " just now, while I was preparing this. Nothing was stored.")
                end
                for _, w in ipairs(watched) do Cue.unchanged(ctx, seq, w.k, w.snap, w.what) end
                if watched.next ~= nil then
                    local after = Seq.following(seq, watched[1].k)
                    if (after and after.k or false) ~= watched.next then
                        fail("changed", "Somebody added or deleted a cue right behind cue " .. cueText(watched[1].k) .. " in sequence " .. seq.no
                            .. " just now, while I was preparing this. Cue " .. cueText(watched[1].k) .. " was not touched.", { retry_safe = true })
                    end
                end
                if last then last() end
                if not effect or allowLive then return places(ctx, seq) end
                if position(ctx, seq) ~= at then return false end
                -- Another cue can have changed since, and with it what tracks where.
                if short then Stage.stopIfLive(effect(true)) end
                return places(ctx, seq)
            end)
            if still then return still end
        end
        fail("changed", "Sequence " .. seq.no .. " went on every time I looked whether this would change the stage, so nothing was changed. "
            .. "Try again when it stays in a cue.", { retry_safe = true })
    end

    -- Tells when a sequence went into a cue that this edit changed, in the moment of the edit. A
    -- start shows up a frame or two later, so nobody can see it before the edit. Nothing jumps then: the
    -- cue comes up as the edit left it.
    --   was:           from Stage.ready
    --   before, after: the sequence, see Book. nil when the edit changes no values
    --   touched:       number of a cue that was edited itself, or nil
    --   trigger:       number of a cue that got another trigger, or nil
    function Stage.moved(ctx, seq, was, before, after, touched, trigger)
        for _ = 1, 3 do ctx:pause() end
        for i, place in ipairs(places(ctx, seq)) do
            local old = was[i]
            if place.k and old and old.k ~= place.k then
                local head = nameOf(seq, place.seq)
                local new = trigger and Seq.goesOn(place.seq, place.k)
                if place.k == 0 then
                    ctx:warn(head .. " started or went on in the same moment, and I cannot read in which cue it is. Look at the stage.")
                elseif place.k == touched or (before and Book.effect(ctx, before, after, place.k) > 0) then
                    ctx:warn(head .. " went to cue " .. cueText(place.k) .. " in the same moment. What this edit changed is on stage there now. "
                        .. "The cue came up like this, so nothing jumped, but tell the operator.")
                end
                if new and new.k == trigger and lower(new.type) ~= "go" then
                    ctx:warn(head .. " went to cue " .. cueText(place.k) .. " in the same moment. " .. "Cue " .. cueText(trigger)
                        .. " is next, and with the new trigger (" .. new.type .. ") it starts by itself. Tell the operator.")
                end
            end
        end
    end
end


-- =============================================================================
-- CHANGE LOG
-- =============================================================================

-- Every change is written to mcp_changes.log: once before it is made and once with the
-- result. After a crash the first line is still there.
local Log = {}
do
    local MAX_BYTES = 5 * 1024 * 1024

    local function write(ctx, entry)
        local size = 0
        local f = io.open(Files.changes, "rb")
        if f then size = f:seek("end") or 0 f:close() end
        if size > MAX_BYTES then
            pcall(os.remove, Files.changes .. ".old")
            pcall(os.rename, Files.changes, Files.changes .. ".old")
        end
        if not Files.append(Files.changes, Json.encode(entry) .. "\n") and not ctx.logFailed then
            ctx.logFailed = true
            ctx:warn("The change log could not be written (" .. Files.changes .. ").")
        end
    end

    local function remember(entry)
        for i, e in ipairs(G.changes) do
            if e.id == entry.id then G.changes[i] = entry return end
        end
        table.insert(G.changes, entry)
        while #G.changes > KEEP_CHANGES do table.remove(G.changes, 1) end
    end

    -- Notes the cues that the next command can make MA3 write into, see noteWritten, with what is in them
    -- now. When the plugin is ended in the middle, that shows whether something happened to them.
    --   cues: list of { k, snap }.   Returns whether there is something new in the entry
    local function expect(entry, cues)
        local new, known = false, {}
        for _, e in ipairs(entry.expected or {}) do known[e.k] = true end
        for _, b in ipairs(cues) do
            if b.snap and not known[b.k] then
                entry.expected = entry.expected or Json.array({})
                table.insert(entry.expected, { k = b.k, print = b.snap.print.values })
                new = true
            end
        end
        return new
    end

    -- For the entry that this request is working on.
    function Log.expect(ctx, cues)
        if ctx.entry and expect(ctx.entry, cues) then write(ctx, ctx.entry) end
    end

    -- An entry that has a number already goes on: another part of the same change follows.
    --   cues: see expect
    function Log.begin(ctx, entry, cues)
        entry.state, ctx.entry = "started", entry
        expect(entry, cues or {})
        if not entry.id then
            G.changeCount = (G.changeCount or 0) + 1
            entry.id = os.date("%y%m%d-%H%M%S") .. "-" .. G.changeCount
            entry.time = os.date("%Y-%m-%d %H:%M:%S")
            entry.request, entry.client, entry.by, entry.op = ctx.id, ctx.clientName, ctx.clientId, ctx.op
            entry.show = Station.network("ShowFile")
        end
        write(ctx, entry)
        remember(entry)
        return entry
    end

    function Log.finish(ctx, entry, state)
        entry.state, entry.expected = state or "done", nil
        write(ctx, entry)
        remember(entry)
        G.lastChange = entry.time .. "  " .. tostring(entry.summary)
        log(ctx.clientName .. ": " .. tostring(entry.summary) .. (entry.state == "done" and "" or " (" .. entry.state .. ")"))
        ctx.logged = true
    end

    -- The same with the results of a pcall. Passes its error on, with the number of the change.
    function Log.close(ctx, entry, ok, err)
        Log.finish(ctx, entry, ok and "done" or "failed")
        if ok then return end
        if type(err) == "table" then err.change_id = entry.id end
        error(err, 0)
    end

    -- The newest changes first: this many, or all back to the one with this id. Also returns how many there
    -- are. Reads the file, so it also knows changes from before a restart. That file gets long, and it takes
    -- a millisecond to decode a line. So this only decodes what it needs.
    function Log.newest(ctx, limit, id)
        local versions, order = {}, {}
        local function add(key, version)
            if not versions[key] then versions[key], order[#order + 1] = {}, key end
            table.insert(versions[key], version)
        end
        for line in (Files.read(Files.changes) or ""):gmatch("[^\n]+") do
            local key = line:match('"id":"([^"]+)"')
            if key then add(key, line) end
            ctx:work(1)
        end
        for _, e in ipairs(G.changes) do add(e.id, e) end
        local out, byId = {}, {}
        for i = #order, 1, -1 do
            local list, e = versions[order[i]], nil
            local wanted = not id or order[i] == id
            for _, v in ipairs(list) do -- on the way back to a change only the undos matter, and what gives cues other numbers
                wanted = wanted or type(v) == "table" or v:find('"undo_of"', 1, true) ~= nil or v:find('"kind":"order"', 1, true) ~= nil or v:find('"kind":"sequence"', 1, true) ~= nil
            end
            if wanted then
                for j = #list, 1, -1 do -- a line can be damaged
                    e = list[j]
                    if type(e) == "string" then
                        ctx:work(20 + #e // 100)
                        e = Json.decode(e)
                    end
                    if type(e) == "table" then break end
                end
            end
            if type(e) == "table" then
                e.undone_by = nil
                out[#out + 1], byId[e.id] = e, e
                if #out == limit or e.id == id then break end
            end
        end
        for _, e in ipairs(out) do -- from the newest on: an undo counts as long as it is not undone itself
            local target = e.undo_of and byId[e.undo_of]
            if target and e.state == "done" and not e.undone_by then target.undone_by = e.id end
        end
        return out, #order
    end

    function Log.find(ctx, id)
        local list = Log.newest(ctx, nil, id)
        local e = list[#list]
        if e and e.id == id then return e end
        fail("not_found", "There is no change \"" .. tostring(id) .. "\" in the change log.")
    end
end


-- =============================================================================
-- PREVIEW: PROGRAMMING THAT NOBODY SEES ON STAGE
-- =============================================================================

-- In Preview the console uses another programmer, one without output. Every user profile has its
-- own, so a colleague with another profile can work in Preview at the same time. But for each
-- channel the console keeps only the value that was set last by anybody in Preview, and takes it
-- away from the others without a word. So:
--   * start with an empty programmer. What was in it before is not ours to clear
--   * do not touch fixtures on which somebody else has values in Preview
--   * never send a command when the console is not in Preview any more
--   * always leave again, also after an error or when the operator stops the agent
local Preview = {}

-- After these errors nothing else may be tried.
local ENDS = { locked = true, stopped = true, left_preview = true, wrong_user = true, show_changed = true }

do
    local LEFT = "Somebody switched Preview off at this station while I was working in it, so I stopped before anything went to the stage."

    function Preview.active() return Prog.environment() == "Preview" end

    local function writeJournal(j) return Files.write(Files.journal, Json.encode(j)) end

    function Preview.journal()
        local text = Files.read(Files.journal)
        if not text or text == "" then return nil end
        return Json.decode(text) or { damaged = true }
    end

    local function dropJournal()
        G.needsRecovery = nil
        if Files.read(Files.journal) then Files.write(Files.journal, "") end
    end

    local function switch(ctx, on)
        local want = on and "Preview" or "Normal"
        ctx:cmd("Preview " .. (on and "On" or "Off"))
        return ctx:waitFor(2, function() return Prog.environment() == want end)
    end

    -- Somebody can switch Preview off at any time, and then ClearAll would empty the live programmer.
    local function guard(ctx, message)
        ctx.guard = function()
            if not Preview.active() then fail("left_preview", message) end
        end
    end

    -- The channels of these values as the console shows them now.
    local function reread(rows)
        local now = {}
        for ui in pairs(rows) do Prog.read(now, math.floor(ui)) end
        return now
    end

    -- Goes into Preview and empties the programmer there. When there was something in it, it is put back
    -- and this stops. What is visible after that belongs to other users: ClearAll does not touch it.
    --   live: the values of this user outside of Preview
    local function enter(ctx, live)
        if not switch(ctx, true) then
            fail("preview_failed", "The console did not switch to Preview. Nothing was changed.")
        end
        guard(ctx, LEFT)
        local shown, known = Prog.scan(ctx).rows, true
        for ui in pairs(shown) do known = known and ctx.othersInPreview ~= nil and ctx.othersInPreview[ui] ~= nil end
        if known then
            ctx:cmd("ClearAll")
            return
        end
        -- Whose values are these? The ones that ClearAll takes away are ours. Nobody sees that they are
        -- gone for a moment, because all of this happens in one frame.
        local undo = ctx:closeUndo() -- Oops does not work while it is open
        local mine, copies, back = {}, true, true
        ctx:hold(function()
            local before = reread(shown)
            ctx:cmd("ClearAll")
            local now = reread(shown)
            for ui, v in pairs(before) do
                if not Value.identical(v, now[ui]) then
                    mine[ui] = v
                    copies = copies and live[ui] ~= nil and Value.same(v, live[ui])
                end
            end
            if next(mine) ~= nil and not copies then
                ctx:cmd("Oops /NoConfirmation")
                now = reread(shown)
                for ui, v in pairs(mine) do back = back and Value.identical(v, now[ui]) end
            end
            ctx.othersInPreview = now
        end)
        ctx:openUndo(undo)
        -- With "Transfer Programmer" the console copies the live values into Preview. Those can go.
        if next(mine) == nil or copies then return end
        local n = countKeys(mine)
        fail("preview_in_use", "In Preview, user " .. tostring(G.user) .. " has " .. (n == 1 and "a value in the programmer that is" or n .. " values in the programmer that are")
            .. " not from me, so nothing was changed. "
            .. (back and "They are still there. " or "I cleared them to find out whose they are, and Oops did not bring all of them back. ")
            .. "Somebody who used this station may need them. When the operator agrees, ma3_recover(override=True) clears them.")
    end

    -- Empties the programmer in Preview. Returns nil, or what went wrong.
    --   mine: the values that were put in. A store has made them inactive in the meantime
    local function clear(ctx, mine)
        ctx:cmd("ClearAll")
        local left = 0
        ctx:waitFor(0.5, function()
            local now = reread(mine)
            left = 0
            for ui, v in pairs(mine) do if now[ui] and v.link == now[ui].link and Value.same(v, now[ui]) then left = left + 1 end end
            return left == 0
        end)
        return left > 0 and left .. " values could not be cleared from the Preview programmer" or nil
    end

    -- The same at the end of an edit, when it is not certain that the console is still in Preview.
    local function clean(ctx, mine)
        local left = "the console left Preview before the values in it could be cleared"
        if not Preview.active() and not switch(ctx, true) then return left end
        guard(ctx, left)
        local ok, problem = pcall(clear, ctx, mine)
        ctx.guard = nil
        if not ok then return type(problem) == "table" and problem.message or tostring(problem) end
        return problem
    end

    -- What this user has in the live programmer. Second result: the channels where another user has the
    -- value that counts.
    local function live(ctx)
        local rows, theirs = Prog.scan(ctx).rows, {}
        for ui, v in pairs(rows) do if Prog.owner(ctx, ui, v) == "not ours" then theirs[ui] = true end end
        for ui in pairs(theirs) do rows[ui] = nil end
        return rows, theirs
    end

    function Preview.needClean()
        if Preview.journal() then
            fail("needs_recovery", "An earlier edit was interrupted and may have left values in the Preview programmer. Nothing was changed. Run ma3_recover first.")
        end
        local env = Prog.environment()
        if env == nil then fail("unreadable", "The console does not tell whether it is in Preview, so nothing was changed.") end
        if env ~= "Normal" then
            fail("in_preview", "This station is already in " .. env .. ", and not because of me. Nothing was changed. Leave it at the console (" .. env .. " Off), then try again.",
                { retry_safe = true })
        end
        Profile.check()
    end

    -- Runs body(pv) in Preview with an empty programmer, and always cleans up. The body calls
    --   pv.free(channels, rows) before it sets values on these channels (a set), in the same frame. It
    --                     stops when somebody else has values there. rows: what the programmer shows there
    --   pv.put(rows)      with the values that it put in, as a table of values
    --   pv.clear()        to empty the programmer for its next edit
    --   made: function that tells what the body has done so far, for when the cleanup fails
    -- Returns the result of the body, and whether the live programmer of this user is the same as
    -- before.
    function Preview.run(ctx, what, body, made)
        Preview.needClean()
        Seq.pool(ctx) -- has to be known before the switch
        ctx.step = "reading the programmer"
        local before, theirsBefore = live(ctx)
        local journal = { request = ctx.id, client = ctx.clientName, user = G.user, what = what, started = os.date("%Y-%m-%d %H:%M:%S") }
        if not writeJournal(journal) then
            fail("unwritable", "The recovery file cannot be written (" .. Files.journal .. "), so nothing was changed.")
        end

        local pv, mine, ready = {}, {}, false
        function pv.put(rows) for ui, v in pairs(rows) do mine[ui] = v end end
        function pv.clear()
            local problem = clear(ctx, mine)
            if problem then fail("not_applied", "MA3 said OK, but " .. problem .. ". Nothing more was changed.") end
            mine = {}
        end
        function pv.free(channels, rows)
            local n, example = 0, nil
            for ui, v in pairs(rows) do
                -- What they have stored already is not active any more. Nothing can happen to that.
                if channels[math.floor(ui)] and v.active and not Value.identical(v, mine[ui]) then n, example = n + 1, example or Channel.info(ctx, ui) end
            end
            if n > 0 then
                fail("preview_in_use", "Another user is working in Preview with the same fixtures and has " .. (n == 1 and "a value" or n .. " values") .. " there, for example "
                    .. example.attribute .. " of fixture " .. tostring(example.fixture) .. ". MA3 keeps only the value that was set last for each channel, so one of you would lose "
                    .. "values without noticing. Theirs are still there, and nothing was stored. Try again when they have stored or cleared them.", { retry_safe = true })
            end
        end

        local result
        local ok, err = pcall(function()
            ctx.step = "entering Preview"
            enter(ctx, before)
            ready = true
            result = body(pv)
        end)
        local cause, code = Station.problem(), "wrong_user"
        if not cause and ready and not Preview.active() then cause, code = LEFT, "left_preview" end
        if not ok and cause then
            -- Whatever went wrong is a consequence of this.
            local e = type(err) == "table" and err or {}
            err = { code = code, message = cause, change_id = e.change_id, result = e.result }
        end

        -- From here on nothing may stop the cleanup.
        ctx.guard = nil
        ctx.cleaning = true
        ctx.step = "leaving Preview"
        local problems = {}
        local function try(fn, ...)
            local okTry, problem = pcall(fn, ...)
            if not okTry then problem = type(problem) == "table" and problem.message or tostring(problem) end
            if problem and problem ~= problems[#problems] then problems[#problems + 1] = problem end
        end
        if ready then try(clean, ctx, mine) end
        if Prog.environment() ~= "Normal" then
            try(function() if not switch(ctx, false) then return "the console did not leave Preview" end end)
        end
        try(Station.check) -- otherwise the last lines looked at the programmer of somebody else
        ctx.cleaning = false

        if #problems == 0 then
            dropJournal()
        else
            G.needsRecovery = table.concat(problems, "; ")
            local text = "The cleanup did not finish: " .. G.needsRecovery .. ". Run ma3_recover, or clear the Preview programmer at the console."
            if not ok and cause == G.needsRecovery then text = "The cleanup did not finish either, so run ma3_recover as soon as this is solved." end
            if ok then
                fail("cleanup_failed", (made and made() .. " " or "") .. text, { result = result })
            elseif type(err) == "table" then
                err.message = err.message .. " " .. text
            else
                err = tostring(err) .. " " .. text
            end
        end
        if not ok then error(err, 0) end

        ctx.cleaning = true
        local after, theirsNow = live(ctx)
        ctx.cleaning = false
        local same = true
        for ui, v in pairs(before) do same = same and (theirsNow[ui] or Value.identical(v, after[ui])) and true end
        for ui in pairs(after) do same = same and (theirsBefore[ui] or before[ui] ~= nil) and true end
        return result, same
    end

    -- Clears what an interrupted request left behind.
    --   override: also what somebody else left in the Preview programmer of this user
    function Preview.recover(ctx, override)
        local journal = Preview.journal()
        if not journal and not override then
            G.needsRecovery = nil
            if Preview.active() then
                fail("in_preview", "This station is in Preview, but not because of an interrupted edit. Leave it at the console with Preview Off.")
            end
            return { recovered = false, message = "There is nothing to recover: no edit was interrupted." }
        end
        journal = journal or {}
        if journal.user and G.user and journal.user ~= G.user then
            local text = "Values of an interrupted edit may still be in the Preview programmer of user " .. journal.user .. ". Clear them at the console, logged in as "
                .. journal.user .. ": Preview On, ClearAll, Preview Off."
            log(text)
            ctx:warn(text .. " I work as user " .. G.user .. " now and cannot reach them.")
            dropJournal()
            return { recovered = false, interrupted = journal.what, started = journal.started,
                message = "Nothing was cleared, see the warning. You can go on. Read the cue again before you repeat the edit: " .. tostring(journal.what) .. "." }
        end
        ctx.cleaning = true
        if not Preview.active() and not switch(ctx, true) then fail("preview_failed", "The console did not switch to Preview.") end
        guard(ctx, "The console left Preview before the values in it could be cleared. Try again.")
        -- ClearAll only empties the programmer of this user. What stays visible belongs to others.
        local shown, n = Prog.scan(ctx).rows, 0
        ctx:hold(function()
            shown = reread(shown)
            ctx:cmd("ClearAll")
            local now = reread(shown)
            for ui, v in pairs(shown) do if not Value.identical(v, now[ui]) then n = n + 1 end end
        end)
        ctx.guard = nil
        if not switch(ctx, false) then fail("cleanup_failed", "The console does not leave Preview. Press Prvw at the console.") end
        ctx.cleaning = false
        dropJournal()
        if journal.damaged then ctx:warn("The recovery file was damaged, so I do not know which edit was interrupted.") end
        return { recovered = true, cleared = n, interrupted = journal.what, started = journal.started,
            message = "The Preview programmer of user " .. tostring(G.user) .. " is empty now."
                .. (journal.what and " Read the cue again before you repeat the edit: " .. journal.what .. "." or "") }
    end
end


-- =============================================================================
-- THE 3D VIEW: PICTURES FOR AGENTS
-- =============================================================================

-- The console draws its 3D view only in a window on one of its screens, and "Store Image /Screen"
-- takes a picture of that screen. So this shows a view with nothing but the 3D window at the station of
-- the agent, takes the pictures, and puts back what was on the screen. The 3D window follows Preview,
-- so a cue can be looked at without playing it.
--
-- The view, the camera and the picture need places in the pools for that time. They are deleted
-- afterwards. What is left after a crash is found by its name and used again.
local Viewer = {}
do
    local VIEW, BEFORE, CAMERA = "MCP 3D", "MCP before 3D", "MCP camera"
    local ROWS, COLUMNS = 13, 36      -- size of the window at first, in fields of the screen
    local HALF_FOV = math.rad(22.5)   -- the camera sees 45 degrees from top to bottom
    local MARGIN = 1.15               -- room around the fixtures in the picture
    local MAX_FPS = 15
    Viewer.LONGEST_FADE = 20

    -- Where the camera looks to, seen from above: 0 is from the audience to the back, 90 from stage right.
    local ANGLES = {
        front = 0, frontleft = 45, left = 90, backleft = 135, back = 180, backright = -135, right = -90, frontright = -45, top = 0,
    }

    local XML = [[<?xml version="1.0" encoding="UTF-8"?>
<GMA3 DataVersion="2.5.1.0">
    <View Name="%s" ScreenContentMask="1" RequestedW="Default" RequestedH="Default">
        <ViewWidget Name="Window3D" Display="1" X="0" Y="0" W="%d" H="%d" MinW="4" MinH="4">
            <View3DSettings ShowTitleBar="No" ShowToolBar="No" FollowPreview="Yes" ShowSelection="No" PointOfOrigin="No" MarkUnpatched="No" ShowFPS="No" ShowLabel="No" ShowLabOnEnd="No" Setup="No">
                <Stage>All</Stage>
            </View3DSettings>
        </ViewWidget>
    </View>
</GMA3>
]]

    -- A free number at the end of a pool with 1,000 places. What an earlier run left behind there goes.
    --   prefix: "View ", "Camera " or "Image 3."
    local function place(ctx, prefix, name)
        for no = 999, 900, -1 do
            local h = Obj.at(prefix .. no)
            if h and name and Obj.name(h) == name then
                ctx:cmd("Delete " .. prefix .. no .. " /NoConfirmation /NoOops")
                h = Obj.at(prefix .. no)
            end
            if not h then return prefix .. no end
        end
        fail("no_place", "The numbers 900 to 999 of the pool \"" .. trim((prefix:gsub("[%d%.]", ""))) .. "\" are all in use, and I need a free one for a moment. Nothing was changed.")
    end

    -- The color of the flash on the screen after each picture. It would tint the next one.
    local function flashColor()
        local ok, found = pcall(function()
            for _, group in ipairs(Obj.children(Root().ColorTheme.ColorGroups)) do
                if Obj.name(group) == "Display" then
                    for _, color in ipairs(Obj.children(group)) do
                        if Obj.name(color) == "Screenshot" then return color end
                    end
                end
            end
        end)
        return ok and found or nil
    end

    local function displayOf(screen)
        local ok, d = pcall(function() return GetDisplayByIndex(screen) end)
        return ok and Obj.is(d) and d or nil
    end

    local function inside(display, name)
        local ok, h = pcall(function() return display:FindRecursive(name) end)
        return ok and Obj.is(h) and h or nil
    end

    -- Width and height of something on the screen, in pixels.
    local function size(h)
        local r = h and Obj.get(h, "AbsRect")
        local w, high = type(r) == "table" and tonumber(r.w), type(r) == "table" and tonumber(r.h)
        if w and high and w > 0 and high > 0 then return w, high end
        return nil
    end

    -- The box around all fixtures, from the floor up, in meters. Second result: how many have a position.
    local function stage(ctx)
        local box, n = nil, 0
        for sf = 0, Fixture.count() - 1 do
            local ok, h = pcall(function() return GetSubfixture(sf) end)
            if ok and h and (tonumber(Obj.field(h, "fid")) or tonumber(Obj.field(h, "cid"))) then
                local at, up, depth = { 0, 0, 0 }, h, 0
                while up and depth < 8 do -- a position is relative to the grouping fixture above
                    for i, key in ipairs({ "PosX", "PosY", "PosZ" }) do at[i] = at[i] + (tonumber(Obj.field(up, key)) or 0) end
                    up, depth = Obj.parent(up), depth + 1
                end
                if at[1] ~= 0 or at[2] ~= 0 or at[3] ~= 0 then
                    n = n + 1
                    box = box or { low = { at[1], at[2], 0 }, high = { at[1], at[2], 0 } }
                    for i = 1, 3 do box.low[i], box.high[i] = math.min(box.low[i], at[i]), math.max(box.high[i], at[i]) end
                end
            end
            ctx:work(4)
        end
        box = box or { low = { -5, -4, 0 }, high = { 5, 4, 5 } }
        for i = 1, 3 do box.low[i], box.high[i] = box.low[i] - (i < 3 and 0.7 or 0), box.high[i] + 0.7 end
        return box, n
    end

    -- Position and direction of a camera that has the whole box in its picture.
    --   aspect: width of the picture divided by its height
    function Viewer.frame(box, angle, aspect)
        local pan, tilt = math.rad(ANGLES[angle]), math.rad(angle == "top" and 90 or 8)
        local forward = { math.sin(pan) * math.cos(tilt), math.cos(pan) * math.cos(tilt), -math.sin(tilt) }
        local right = { math.cos(pan), -math.sin(pan), 0 }
        local up = { math.sin(pan) * math.sin(tilt), math.cos(pan) * math.sin(tilt), math.cos(tilt) }
        local center, distance = {}, 1
        for i = 1, 3 do center[i] = (box.low[i] + box.high[i]) / 2 end
        local tall = math.tan(HALF_FOV) / MARGIN
        for corner = 0, 7 do
            local x, y, z = 0, 0, 0
            for i = 1, 3 do
                local p = (corner // 2 ^ (i - 1) % 2 == 1 and box.high[i] or box.low[i]) - center[i]
                x, y, z = x + p * right[i], y + p * up[i], z + p * forward[i]
            end
            distance = math.max(distance, math.abs(y) / tall - z, math.abs(x) / (tall * aspect) - z)
        end
        return {
            PosX = center[1] - forward[1] * distance, PosY = center[2] - forward[2] * distance, PosZ = center[3] - forward[3] * distance,
            Pan = ANGLES[angle], Tilt = angle == "top" and 90 or 8, Roll = 0, FOV = 45, Zoom = 0.5,
        }
    end

    -- What was asked for: the name of an angle, or a camera from the pool of this user by name or number.
    local function cameraFor(text)
        local angle = lower(text):gsub("[^a-z]", "")
        if ANGLES[angle] and not text:find("%d") then return angle end
        local names = {}
        local ok, cameras = pcall(function() return CurrentProfile().Cameras end)
        for _, h in ipairs(ok and cameras and Obj.children(cameras) or {}) do
            local name = Obj.name(h)
            if Obj.no(h) == tonumber(text) or name and lower(name) == lower(text) then return nil, h end
            if name and #names < 30 then names[#names + 1] = name end
        end
        fail("bad_argument", "There is no camera \"" .. text .. "\". Use front, front left, left, back left, back, back right, right, front right or top, "
            .. "or a camera from the pool of user " .. tostring(Station.user()) .. ": " .. table.concat(names, ", ") .. ".")
    end

    local function attempt(fn, ...)
        local ok, problem = pcall(fn, ...)
        if ok then return nil end
        return type(problem) == "table" and problem.message or tostring(problem)
    end

    -- Puts back what was on the screen, and deletes everything that was needed for the pictures.
    local function close(ctx, v)
        local cleaning, problem, left = ctx.cleaning, nil, {}
        ctx.cleaning, ctx.guard = true, nil
        if v.color then attempt(function() v.color:Set("RGBA", v.flash) end) end
        if v.shown then
            problem = attempt(ctx.cmd, ctx, v.before .. ' /Screen "' .. v.screen .. '"')
            if not problem and not v.had3D and not ctx:waitFor(1, function() return not inside(displayOf(v.screen), "Win3D") end) then
                problem = "MA3 said OK, but the 3D view is still there"
            end
        end
        for _, address in ipairs({ v.image or false, v.view or false, v.camera or false, not problem and v.before or false }) do
            if address and Obj.at(address) then
                attempt(ctx.cmd, ctx, "Delete " .. address .. " /NoConfirmation /NoOops")
                if Obj.at(address) then left[#left + 1] = address end
            end
        end
        ctx.cleaning, G.viewer = cleaning, nil
        if problem then
            ctx:warn("The view that was on screen " .. v.screen .. " before could not be put back (" .. problem .. "). It is stored as " .. v.before .. " \"" .. BEFORE .. "\".")
        end
        if #left > 0 then ctx:warn("These could not be deleted and are of no use any more: " .. table.concat(left, ", ") .. ".") end
    end

    local function open(ctx, v, wanted)
        local angle, own = cameraFor(wanted)
        local display = displayOf(v.screen)
        if not display then fail("no_screen", "This station has no open screen " .. v.screen .. ". Nothing was changed.") end
        local on = ' /Screen "' .. v.screen .. '"'

        ctx.step = "opening the 3D view"
        v.had3D = inside(display, "Win3D") ~= nil
        v.before = place(ctx, "View ", BEFORE)
        ctx:cmd("Store " .. v.before .. on .. " /NoConfirmation /NoOops")
        if not Obj.at(v.before) then fail("no_3d", "MA3 did not store what is on screen " .. v.screen .. ", so I could not put it back later. Nothing was changed.") end
        ctx:cmd("Label " .. v.before .. ' "' .. BEFORE .. '" /NoOops')
        v.view = place(ctx, "View ", VIEW)
        ctx:cmd("Store " .. v.view .. on .. " /NoConfirmation /NoOops")
        local file, h = "mcp_view.xml", Obj.at(v.view)
        local written = Files.write(Files.dir .. "/" .. file, string.format(XML, VIEW, COLUMNS, ROWS))
        local ok, imported = pcall(function() return h:Import(Files.dir, file) end)
        pcall(os.remove, Files.dir .. "/" .. file)
        local widget = h and Obj.first(h)
        if not (written and ok and imported and widget) then fail("no_3d", "The console did not take over the 3D view, so there is no picture.") end

        local window
        local function show()
            v.shown = true
            ctx:cmd(v.view .. on)
            ctx:waitFor(3, function() window = inside(display, "Win3D") return size(window) ~= nil end)
            if not size(window) then fail("no_3d", "The 3D window did not open on screen " .. v.screen .. ".") end
        end
        show()
        -- The size of the screen decides how many fields are visible. What sticks out would be cut off.
        local w, tall = size(window)
        local seenW, seenH = size(inside(display, "ScreenScroll"))
        if seenW then
            local columns = math.max(4, math.min(COLUMNS, math.floor(COLUMNS * seenW / w + 0.02)))
            local rows = math.max(4, math.floor(ROWS * seenH / tall + 0.02))
            if columns ~= COLUMNS or rows ~= ROWS then
                widget:Set("W", columns)
                widget:Set("H", rows)
                show()
                ctx:waitFor(1, function() window = inside(display, "Win3D") or window local now = size(window) return now and now ~= w end)
                w, tall = size(window)
            end
        end

        local box, positioned = stage(ctx)
        if positioned == 0 then
            ctx:warn("No fixture has a position in the patch, so the 3D view cannot show what the light looks like. The positions belong in the 3D settings of the patch.")
        end
        if angle then
            v.camera = place(ctx, "Camera ", CAMERA)
            ctx:cmd("Store " .. v.camera .. " /NoConfirmation /NoOops")
            own = Obj.at(v.camera)
            if not own then fail("no_3d", "The console did not store a camera.") end
            own:Set("Name", CAMERA)
            for key, value in pairs(Viewer.frame(box, angle, w / tall)) do own:Set(key, value) end
        end
        window:Get("WindowSettings"):Set("Camera", own)

        v.image = place(ctx, "Image 3.")
        v.color = flashColor()
        v.flash = v.color and Obj.get(v.color, "RGBA")
        if v.flash then v.color:Set("RGBA", "00000000") else v.color = nil end
        ctx:pause(0.7) -- the camera flies to its place
        v.angle = angle and wanted or Obj.name(own)
    end

    -- Opens the 3D view, runs body(v), and always puts the screen back.
    function Viewer.run(ctx, screen, camera, body)
        local old = G.viewer
        if old then -- the plugin was ended in the middle of it
            -- In another show, these numbers belong to something else.
            local h = old.show == ctx.show and old.before and Obj.at(old.before)
            if h and Obj.name(h) == BEFORE then close(ctx, old) else G.viewer = nil end
        end
        local v, result = { screen = screen, pictures = 0, show = ctx.show }, nil
        G.viewer = v
        local ok, err = pcall(function()
            open(ctx, v, camera)
            result = body(v)
        end)
        close(ctx, v)
        if not ok then error(err, 0) end
        return result
    end

    -- Takes a picture and writes it into the exchange folder.
    function Viewer.picture(ctx, v, width)
        ctx:cmd("Store " .. v.image .. ' /Screen "' .. v.screen .. '" /Overwrite /NoConfirmation /NoOops /XResolution "' .. width .. '"')
        ctx:pause(0.02)
        local h
        local there = ctx:waitFor(2, function()
            h = Obj.at(v.image)
            local content = h and Obj.get(h, "FileContent")
            return content ~= nil and #tostring(content) > 0
        end)
        if not there then
            fail("no_picture", "The console said OK, but the picture of screen " .. v.screen .. " is empty. Is that screen open at the station " .. tostring(Station.network("HostName")) .. "?")
        end
        local file = string.format("mcp_frame_%s_%04d.xml", v.id, v.pictures + 1)
        local ok, done = pcall(function() return h:Export(Files.dir, file) end)
        if not (ok and done) then fail("unwritable", "The picture could not be written to " .. Files.dir .. ".") end
        v.pictures = v.pictures + 1
    end

    -- How long a cue takes until it is complete, as far as its own times say.
    function Viewer.duration(props)
        local longest = 0
        for _, p in ipairs(props.parts) do
            longest = math.max(longest, (p.fade_in or 0) + (p.delay_in or 0), (p.fade_out or 0) + (p.delay_out or 0))
        end
        return longest
    end

    -- Films for some seconds. at(t) is called before every picture. Returns the time of each picture.
    function Viewer.film(ctx, v, seconds, width, at)
        local times, start = Json.array({}), clock()
        while true do
            local t = clock() - start
            if t >= seconds then return times end
            at(t)
            t = clock() - start
            Viewer.picture(ctx, v, width)
            times[#times + 1] = round(t)
            local rest = t + 1 / MAX_FPS - (clock() - start)
            if rest > 0.005 then ctx:pause(rest) end
        end
    end
end


-- =============================================================================
-- BACKUPS
-- =============================================================================

-- Copies one part of a cue over the same part of another one. The store settings of this user count for a
-- copy too, so the command says what it needs: "Cue Only" also writes into the cue behind the copy.
local function copyPart(ctx, from, to, no, change)
    ctx:cmd("Copy " .. from .. " Part " .. no .. " At " .. to .. " Part " .. no
        .. ' /CopyCueSource "Content" /CopyCueDestination "Overwrite" /CueOnly "Off" /TrackingShield "Off" /NoConfirmation', change)
end

-- Copies a cue with everything that belongs to it, one part after the other. Never copy a cue as a whole
-- (Copy Sequence 1 Cue 5 At ...): when one part of it has the absolute value of a channel and another one
-- the relative value, MA3 2.5.1 adds releases to the copy and puts values into the wrong part. Worse, after
-- some of these copies nothing that sequences play reaches the stage any more, and cues are copied without
-- their values, until the console is started again.
--   from, to: addresses;  source: handle of the cue that is copied
--   over:     there is a cue already, and it is replaced. A part that only this one has stays
local function copyCue(ctx, from, source, to, over, change)
    local had = {}
    for _, p in ipairs(Cue.parts(source)) do
        had[p.no] = true
        copyPart(ctx, from, to, p.no, change)
    end
    local h = not over and Obj.at(to)
    if not h then return end
    -- What belongs to the cue and not to a part did not come along. And a new cue always gets a part 0.
    for _, p in ipairs(Cue.parts(h)) do if not had[p.no] then ctx:cmd("Delete " .. to .. " Part " .. p.no .. " /NoConfirmation", change) end end
    for _, name in ipairs({ "Release", "Assert", "AllowDuplicates", "TrigType", "TrigTime", "MIBPreference", "Note" }) do
        local text = Obj.text(source, name)
        if text and text ~= (Obj.text(h, name) or "") then pcall(function() h:Set(name, text) end) end
    end
    local breaks = (Cue.flag(source, "Break") or ""):match("^%a+ %d+")
    if breaks then ctx:cmd("Assign " .. breaks .. " At " .. to .. " /NoConfirmation", change) end
end

-- Before a cue is overwritten, merged into or deleted, it is copied to the sequence
-- "MCP Backup". Nothing is changed when the copy is not the same as the original.
local Backup = { OBJECT = "MCP Backup", FIRST = 9001, LAST = 9999, COPY = BACKUP_SEQUENCE_NAME .. " of " }
do
    -- Whether a sequence with this name holds backups: of cues, or of a whole sequence.
    function Backup.named(name)
        return name == BACKUP_SEQUENCE_NAME or (name or ""):sub(1, #Backup.COPY) == Backup.COPY
    end

    -- Whether a group or a preset is a backup.
    function Backup.object(h)
        local no = Obj.no(h)
        return no ~= nil and no >= Backup.FIRST and no <= Backup.LAST and (Obj.name(h) or ""):sub(1, #Backup.OBJECT) == Backup.OBJECT
    end

    function Backup.sequence(ctx)
        for _, h in ipairs(Obj.children(Seq.pool(ctx))) do
            if Obj.name(h) == BACKUP_SEQUENCE_NAME then return { no = Obj.no(h), h = h, name = BACKUP_SEQUENCE_NAME } end
        end
        return nil
    end

    -- Creates the backup sequence when it is missing. A store creates it, and in Preview with
    -- an empty programmer that store takes nobody's values.
    local function ready(ctx)
        local b = Backup.sequence(ctx)
        if b then return b end
        local no
        for n = BACKUP_SEQUENCE_FIRST, BACKUP_SEQUENCE_LAST do
            if not Seq.find(ctx, n) then no = n break end
        end
        if not no then fail("backup_failed", "There is no free sequence number for the backups (9900 to 9999). Nothing was changed.") end
        Preview.run(ctx, "creating the backup sequence", function()
            ctx:cmd("Store Sequence " .. no .. " Cue 1 /Programmer /Active /NoConfirmation")
            ctx:cmd("Label Sequence " .. no .. ' "' .. BACKUP_SEQUENCE_NAME .. '"')
        end, function() return "Your cue was not changed yet: this was about the sequence for the backups." end)
        b = Backup.sequence(ctx)
        if not b then fail("backup_failed", "The backup sequence could not be created. Your cues were not changed.") end
        return b
    end
    Backup.ready = ready

    -- Copies the cue and checks the copy. Returns { sequence, cue, of, print }, or nil when there
    -- was nothing to copy. Not from inside Preview.
    --   always: also copy a cue without values. Its name and timing are in the change log anyway,
    --           so a copy that does not work out is no reason to stop then.
    function Backup.copy(ctx, seq, k, snap, always)
        local empty = snap and snap.count == 0 and snap.readable
        if not snap or (empty and not always) then return nil end
        local b = ready(ctx)
        local cues = Seq.cues(b)
        local free = (#cues > 0 and cues[#cues].k // 1000 or 0) + 1
        local source = Cue.find(seq, k)
        if not source then Cue.unchanged(ctx, seq, k, snap) end -- tells that it is gone
        local copied, why = pcall(copyCue, ctx, Cue.address(seq, k), source, Cue.address(b, free * 1000), false)
        ctx:pause()
        local h = Cue.find(b, free * 1000)
        local parts = copied and h and Cue.values(ctx, h)
        local print = parts and Cue.valuesPrint(ctx, parts)
        if parts and (print == snap.print.values or (snap.readable and Cue.sameValues(parts, snap.parts))) then
            if not snap.readable then
                ctx:warn("Cue " .. cueText(k) .. " was copied to the backup sequence, but the console does not hand out its values, so the copy could not be checked.")
            elseif print ~= snap.print.values then
                ctx:warn("The backup of cue " .. cueText(k) .. " holds the same values, but not every detail of them (for example a recipe, or times per fixture).")
            end
            local label = "Seq " .. seq.no .. " Cue " .. cueText(k):gsub("%.", "_") .. os.date("  %Y-%m-%d %H:%M")
            pcall(function() ctx:cmd("Set " .. Cue.address(b, free * 1000, 0) .. ' Property "Name" "' .. label .. '"') end)
            -- of: fingerprint of the cue it was made from;  print: fingerprint of the backup itself
            return { sequence = b.no, cue = free * 1000, of = snap.print.values, print = print }
        end
        if not copied and type(why) == "table" and ENDS[why.code] then error(why, 0) end
        Cue.unchanged(ctx, seq, k, snap)
        if empty then
            ctx:warn("Cue " .. cueText(k) .. " holds no values and could not be copied to the backup sequence. Its name, timing and trigger are in the change log.")
            return nil
        end
        fail("backup_failed", "The backup of cue " .. cueText(k) .. " is not the same as the original"
            .. (not copied and type(why) == "table" and " (" .. why.message .. ")" or "")
            .. ". The cue itself was not changed. Pass backup=False to go on without a backup.")
    end
end


-- =============================================================================
-- CHANGING CUES
-- =============================================================================

local Edit = {}
do
    -- Sets a property. Goes through the command line, so that it belongs to the same undo step
    -- as the rest, and sets the object directly when that did not work.
    -- Returns whether matches(h) is true afterwards.
    local function set(ctx, h, address, property, value, matches)
        local ok, err = pcall(function()
            ctx:cmd("Set " .. address .. ' Property "' .. property .. '" "' .. value .. '"', true)
        end)
        if not ok and (type(err) ~= "table" or ENDS[err.code]) then error(err, 0) end
        if matches(h) then return true end
        ctx:pause()
        if matches(h) then return true end
        pcall(function() h:Set(property, value) end)
        ctx:pause()
        return matches(h)
    end

    local function mustSet(ctx, h, address, property, value, matches)
        if set(ctx, h, address, property, value, matches) then return end
        fail("not_applied", "MA3 did not take " .. property .. " \"" .. value .. "\" for " .. address .. ". It is \"" .. tostring(Obj.text(h, property)) .. "\".")
    end

    -- Writes the name or the command of a cue or part, also one with quotes, which the command line
    -- cannot take. Returns whether the console kept exactly this text.
    function Edit.text(ctx, h, address, property, value)
        local function same()
            if property == "Name" then return Cue.given(Cue.name(h)) == Cue.given(value) end
            return (Obj.text(h, property) or "") == value
        end
        if same() then return true end
        if property == "Name" and value == "" then value = "[]" end -- so it shows its presets again, see Cue.given
        -- The command line would replace a $variable by its content.
        if not value:find('["$' .. CONTROL .. "]") then return set(ctx, h, address, property, value, same) end
        ctx.touched = true
        pcall(function() h:Set(property, value) end)
        ctx:pause()
        return same()
    end

    -- Makes a time follow another one again, as an out fade follows the in fade until it is set.
    --   text: what the console calls that: "CueTiming"
    function Edit.unsetTime(ctx, h, address, property, text)
        return set(ctx, h, address, property, text, function(x) return Obj.time(x, property) == text end)
    end

    -- Sets a property that only some cues have, see Cue.flag. "" takes it away again. Returns whether
    -- it worked.
    function Edit.flag(ctx, h, address, property, value)
        local function same(x) return (Cue.flag(x, property) or "") == value end
        if same(h) then return true end
        if property ~= "Break" or value == "" then return set(ctx, h, address, property, value, same) end
        -- A tracking break is a filter or a world that is assigned to the cue: "Filter 1 'All'"
        local what = value:match("^%a+ %d+")
        if what then
            ctx:cmd("Assign " .. what .. " At " .. address .. " /NoConfirmation", true)
            ctx:waitFor(0.2, function() return same(h) end)
        end
        return same(h)
    end

    local function seconds(n)
        return (string.format("%.3f", n):gsub(",", "."):gsub("0+$", ""):gsub("%.$", ""))
    end

    function Edit.checkTiming(t)
        for _, pair in ipairs(Cue.TIMES) do
            local v = t[pair[1]]
            if v ~= nil and (type(v) ~= "number" or v < 0 or v > 86400) then
                fail("bad_argument", pair[1] .. " must be a time in seconds, 0 or more.")
            end
        end
    end

    -- Timing lives on the part, in seconds.
    function Edit.timing(ctx, seq, k, partNo, t)
        local cue = Cue.need(seq, k)
        local part = Cue.part(cue, partNo)
        if not part then fail("not_found", Cue.address(seq, k) .. " has no part " .. partNo .. ".") end
        for _, pair in ipairs(Cue.TIMES) do
            local v = t[pair[1]]
            if v ~= nil then
                mustSet(ctx, part, Cue.address(seq, k, partNo), pair[2], seconds(v), function(h)
                    return Obj.sameTime(Obj.time(h, pair[2]), v)
                end)
            end
        end
    end

    local TRIGGERS = { go = "Go", time = "Time", follow = "Follow", sound = "Sound", bpm = "BPM" }
    function Edit.checkTrigger(t)
        local kind = TRIGGERS[lower(t.type or "")]
        if not kind then fail("bad_argument", "The trigger must be Go, Time, Follow, Sound or BPM.") end
        if t.time ~= nil and (type(t.time) ~= "number" or t.time < 0 or t.time > 86400) then
            fail("bad_argument", "The trigger time must be in seconds, 0 or more.")
        end
        return kind
    end

    -- The trigger lives on the cue. The type goes first: changing it resets the time.
    function Edit.trigger(ctx, seq, k, t)
        local cue, kind = Cue.need(seq, k), Edit.checkTrigger(t)
        local address = Cue.address(seq, k)
        if lower(Obj.text(cue, "TrigType") or "") ~= lower(kind) then
            mustSet(ctx, cue, address, "TrigType", kind, function(h) return lower(Obj.text(h, "TrigType") or "") == lower(kind) end)
        end
        if t.time ~= nil and (kind == "Time" or kind == "Follow") then
            mustSet(ctx, cue, address, "TrigTime", seconds(t.time), function(h)
                return Obj.sameTime(Obj.time(h, "TrigTime"), t.time)
            end)
        end
    end

    -- The trigger { type, time } that a cue has after this edit, see Stage. The cue need not
    -- exist yet, and t can be nil.
    function Edit.triggerAfter(seq, k, t)
        local h = Cue.find(seq, k)
        local now = { type = h and Obj.text(h, "TrigType") or "Go", time = h and Obj.time(h, "TrigTime") or 0 }
        if t then
            local kind = Edit.checkTrigger(t)
            if lower(kind) ~= lower(now.type) then now = { type = kind, time = 0 } end
            if t.time ~= nil and (kind == "Time" or kind == "Follow") then now.time = t.time end
        end
        return now
    end

    -- Names a part (part 0 is the name of the cue). Returns the name the console kept.
    function Edit.name(ctx, seq, k, partNo, name)
        local part = Cue.part(Cue.need(seq, k), partNo)
        if not part then return nil end
        local taken = set(ctx, part, Cue.address(seq, k, partNo), "Name", name, function(h) return lower(Cue.name(h) or "") == lower(name) end)
        if not taken then ctx:warn("The console named it \"" .. tostring(Cue.name(part)) .. "\" instead of \"" .. name .. "\".") end
        return Cue.name(part)
    end

    -- What a store may not depend on in this user's store settings. The others are given with every
    -- command, but no option of the command switches this one off.
    function Edit.checkStorePreferences()
        local ok, prefs = pcall(function() return CurrentProfile().StorePreferences end)
        if not ok or not prefs then return end
        local look = lower(Obj.text(prefs, "StoreLook") or "no")
        if look ~= "no" and look ~= "off" and look ~= "false" and look ~= "0" then
            fail("store_settings", "The store setting \"Look\" is on for this user. MA3 would store every fixture that gives light, not just these values. Switch it off at the console first.")
        end
    end

    -- One Store command for a cue or a part. It takes the active values of this user.
    --   mode: nil for something new, "merge" or "overwrite" for something that exists
    -- Only sends the command. A pause has to follow before anything is read back.
    function Edit.store(ctx, seq, k, partNo, mode, cueOnly)
        local how = ({ merge = " /Merge", overwrite = " /Overwrite" })[mode] or ""
        ctx:cmd("Store " .. Cue.address(seq, k, partNo) .. how .. ' /CueOnly "' .. (cueOnly and "On" or "Off")
            .. '" /TrackingShield "Off" /Programmer /Active /NoConfirmation', true)
    end

    -- Whether a stored value follows every preset of the value in the programmer.
    local function follows(stored, v)
        local presets = Value.presets(stored)
        for address in pairs(Value.presets(v)) do if not presets[address] then return false end end
        return true
    end

    -- Reads the cue back and compares it with what should be in it.
    --   expected: { [channel] = { value, optional } }. An optional value may belong to another user, so
    --             it need not be in the cue
    --   before:   the rows of this part before the store, {} for a new one
    -- Returns the snapshot and what was found. foreign: the channels that do not belong to this edit
    function Edit.verify(ctx, seq, k, partNo, expected, before, mode)
        local snap, last
        ctx:waitFor(0.5, function()
            local h = seq.h and Cue.find(seq, k)
            if not h then return false end
            snap = Cue.snapshot(ctx, h)
            local settled = last == snap.print.values
            last = snap.print.values
            return settled and next(Cue.rowsOf(snap, partNo)) ~= nil
        end)
        local r = { missing = 0, different = 0, extra = 0, unlinked = 0, stored = 0, skipped = 0, unsure = 0, readable = true, foreign = {} }
        if not snap then r.cueMissing = true return nil, r end
        for _, p in ipairs(snap.parts) do
            if p.no == partNo then r.readable = p.readable r.own = p.own end
        end
        local rows = Cue.rowsOf(snap, partNo)
        r.stored = countKeys(rows)
        for ui, e in pairs(expected) do
            local s = rows[ui]
            if not s then
                if e.optional then r.skipped = r.skipped + 1 else r.missing = r.missing + 1 end
            elseif not Value.same(e.value, s) then
                if e.optional then r.unsure = r.unsure + 1 else r.different = r.different + 1 end
            elseif not follows(s, e.value) then
                r.unlinked = r.unlinked + 1
            end
            ctx:work(1)
        end
        for ui, s in pairs(rows) do
            if not expected[ui] and not s.cooked and not (mode == "merge" and Value.stored(s, before[ui])) then
                r.extra, r.foreign[ui] = r.extra + 1, true
            end
            ctx:work(1)
        end
        return snap, r
    end

    -- A sentence when the store did not do what it should, or nil.
    function Edit.problem(r, where, wanted)
        if r.cueMissing then return "stored_empty", "MA3 said OK, but " .. where .. " does not exist afterwards." end
        if not r.readable then return nil end
        if r.stored == 0 and wanted > 0 then
            return "stored_empty", "MA3 said OK, but " .. where .. " holds no values."
        end
        local parts = {}
        if r.missing > 0 then parts[#parts + 1] = r.missing .. " values are missing" end
        if r.different > 0 then parts[#parts + 1] = r.different .. " values are different" end
        if r.extra > 0 then parts[#parts + 1] = r.extra .. " values are in it that do not belong to this edit" end
        if #parts == 0 then return nil end
        return "stored_wrong", "MA3 said OK, but " .. where .. " does not hold what was asked: " .. table.concat(parts, ", ") .. "."
    end
end


-- =============================================================================
-- OTHER OBJECTS THAN CUES
-- =============================================================================

-- Changes to properties of fixtures, groups, presets, sequences and so on, with a line in the change
-- log and an undo. Cues have their own way, see Edit.
--
-- On onPC 2.5.1 the command Set X Property "P" "v" is one step for Oops. Handle:Set changes the same
-- property, but Oops does not know about it.
local Thing = {}
do
    -- Properties as the console shows them where they can be edited: { PosX = "-2.800" }
    function Thing.read(h, names)
        local out = {}
        for _, name in ipairs(names) do out[name] = Obj.text(h, name) or "" end
        return out
    end

    -- "2.5" and "2.500" and "   2.50" are the same, but not as names.
    function Thing.same(a, b, property)
        a, b = trim(a or ""), trim(b or "")
        local x, y = tonumber(a), tonumber(b)
        if x and y and property ~= "Name" then return math.abs(x - y) <= 0.0051 end
        return a == b
    end

    -- Sets one property with a command and reads it back.
    --   address: "Fixture 41";  value: what a person would type
    function Thing.set(ctx, address, h, name, value)
        value = tostring(value)
        if value:find('["$]') then fail("bad_argument", "Quotes and $ are not possible in \"" .. name .. "\".") end
        ctx:cmd("Set " .. address .. ' Property "' .. name .. '" "' .. value .. '"', true)
        local now = Obj.text(h, name) or ""
        if not Thing.same(now, value, name) then
            fail("not_applied", "MA3 said OK, but " .. name .. " of " .. address .. " is \"" .. now .. "\" and not \"" .. value .. "\".")
        end
        return now
    end

    -- Makes one change: one step for Oops, one entry in the change log, also when it fails in the middle.
    --   entry: { kind =, summary =, items = }   run(entry) does the work and can add to the entry
    function Thing.change(ctx, entry, run)
        ctx:openUndo("MCP: " .. tostring(entry.summary):sub(1, 60))
        Log.begin(ctx, entry)
        local ok, result = pcall(run, entry)
        ctx.cleaning = true -- only the log and the answer are missing
        Log.close(ctx, entry, ok, result)
        return result, entry.id
    end

    -- Changes with kind "props" can be undone as they are. Their items are
    --   { address = "Fixture 41", before = { PosX = "-2.800" }, after = { PosX = "2.500" } }
    -- An item without "after" was not reached any more. Set it as soon as the values are in.
    --   items: { { address =, h =, values = { PosX = 2.5 } } };  more: other fields for the entry
    function Thing.setAll(ctx, summary, items, more)
        local entry = { kind = "props", summary = summary, items = Json.array({}) }
        for key, v in pairs(more or {}) do entry[key] = v end
        for i, item in ipairs(items) do
            local names = {}
            for name in pairs(item.values) do names[#names + 1] = name end
            table.sort(names)
            item.names = names
            entry.items[i] = { address = item.address, name = Obj.name(item.h), before = Thing.read(item.h, names) }
        end
        local _, id = Thing.change(ctx, entry, function()
            for i, item in ipairs(items) do
                for _, name in ipairs(item.names) do
                    Thing.set(ctx, item.address, item.h, name, item.values[name])
                    entry.items[i].after = entry.items[i].after or {}
                    entry.items[i].after[name] = Obj.text(item.h, name) or ""
                end
                ctx:work(20)
            end
        end)
        return entry, id
    end

    -- While somebody has the patch menu open, MA3 works on a copy of the patch. Changes from another
    -- station are refused then, and those from the same station are lost when it is closed.
    function Thing.patchOpen()
        local ok, data = pcall(ShowData)
        for _, c in ipairs(ok and data and Obj.children(data) or {}) do
            if Obj.name(c) == "Patch" and #Obj.children(c) > 0 then
                return "Somebody has the patch menu open, so changes to the patch would be refused or lost. Nothing was changed. Ask the operator to close it."
            end
        end
        return nil
    end

    -- For an undo that has nothing to do: it would count as done, and the change could never be undone later.
    function Thing.nothingLeft(problem)
        fail("cannot_undo", problem and "There is nothing left to undo: " .. problem:match("^[^:]*: (.-)%. Nothing was undone") .. "." or
            "Everything is as it was before this change already, so there is nothing to undo.")
    end

    -- How each kind of change is undone: Thing.undo[kind] = function(ctx, change, a) return result end
    -- ma3_undo_change has made sure that it was not undone before. The function does everything else:
    -- a.dry_run, stopping with fail("changed", ...) when somebody changed the same since then unless
    -- a.override, and an entry of its own with undo_of = change.id, of a kind that can be undone too.
    Thing.undo = {}

    Thing.undo.props = function(ctx, change, a)
        if change.setup then Setup.require(ctx, "the undo of a change to the rig") end
        local items, does, newer = {}, Json.array({}), {}
        for _, item in ipairs(change.items or {}) do
            local after, unsure = item.after or {}, change.state == "started" -- it was interrupted, and nobody noted how far it came
            local h = (item.after or unsure) and Obj.at(item.address)
            if (item.after or unsure) and not h then
                newer[#newer + 1] = item.address .. " does not exist any more"
            elseif h then
                local values, any = {}, false
                for name, was in pairs(item.before) do
                    if unsure and not after[name] then
                        local now = Obj.text(h, name) or ""
                        if not Thing.same(now, was, name) then
                            newer[#newer + 1] = name .. " of " .. item.address .. " is \"" .. now .. "\" now, and this change was interrupted, so I cannot tell who did that"
                            values[name], any = was, true
                        end
                    elseif after[name] then
                        local now = Obj.text(h, name) or ""
                        if not Thing.same(now, item.after[name], name) and not Thing.same(now, was, name) then
                            newer[#newer + 1] = name .. " of " .. item.address .. " is \"" .. now .. "\" now"
                        end
                        if not Thing.same(now, was, name) then values[name], any = was, true end
                    end
                end
                if any then
                    items[#items + 1] = { address = item.address, h = h, values = values }
                    does[#does + 1] = "put back " .. table.concat((function() local t = {} for n, v in pairs(values) do t[#t + 1] = n .. " \"" .. v .. "\"" end table.sort(t) return t end)(), ", ") .. " of " .. item.address
                end
            end
        end
        local problem = #newer > 0 and "Somebody changed the same things since then: " .. table.concat(newer, "; ")
            .. ". Nothing was undone. To lose the newer values, use override=True." or nil
        if a.dry_run then return { dry_run = true, summary = change.summary, does = does, would_stop = not a.override and problem or nil } end
        if problem and not a.override then fail("changed", problem) end
        if #items == 0 then Thing.nothingLeft(problem) end
        local again = tostring(change.summary):match("^Undid: (.*)$")
        local _, id = Thing.setAll(ctx, again and "Redid: " .. again or "Undid: " .. tostring(change.summary):gsub("^Redid: ", ""), items,
            { undo_of = change.id, setup = change.setup, kind = change.kind })
        return { undone = change.id, summary = change.summary, does = does, change_id = id }
    end

    -- Saves the show under its own name, before something that Oops may not take back. MA3 keeps the
    -- file from before that in its folder "backups". The trap: without the name in quotes MA3 takes the option
    -- for one. It saves a new show "NoConfirmation" and goes on working in that.
    function Thing.saveShow(ctx)
        local show = Station.network("ShowFile")
        if not show or trim(show) == "" or tostring(show):find('["$]') then
            fail("not_saved", "The show has no name that I can save it under (" .. tostring(show) .. "). Save it at the console first. Nothing was changed.")
        end
        ctx:cmd('SaveShow "' .. show .. '" /NoConfirmation')
        ctx:waitFor(10, function()
            local ok, need = pcall(NeedShowSave)
            return ok and need == false
        end)
        ctx:pause(0.5)
    end
end


-- =============================================================================
-- OPERATIONS
-- =============================================================================

-- Every request names one of these.
--   level:   the mode it needs ("off": always allowed). "program" and "full" also mean that it
--            can change something
--   anytime: function of its arguments: whether this call may run in every mode
local Ops = {}
local function operation(name, level, what, run, anytime)
    Ops[name] = { level = level, what = what, run = run, anytime = anytime }
end

local function integer(v, what, min, max, default)
    if v == nil then v = default end
    local n = tonumber(v)
    if not n or n ~= math.floor(n) or n < min or n > max then
        fail("bad_argument", what .. " must be a whole number from " .. min .. " to " .. max .. ".")
    end
    return math.floor(n)
end

local function cueNumber(v)
    return integer(v, "The cue number (in thousandths)", 1, 999999999)
end

local function percent(v, what)
    if type(v) ~= "number" or v ~= v or v < 0 or v > 100 then
        fail("bad_argument", what .. " must be from 0 to 100.")
    end
    return v
end

-- A level in percent as it goes into an answer. The console has 50 as 49.999999.
local function shown(level) return level and math.floor(level * 100 + 0.5) / 100 end

-- Times inside value data can come as fixed point numbers.
local function valueTime(n)
    if n == nil or n == 0 then return nil end
    if math.abs(n) > 1048576 then n = n / 16777216 end
    return round(n)
end

-- Adds a value to the fields of an answer. The absolute and the relative one have different names.
local function valueOut(ctx, r, ui, v)
    local relative = ui % 1 ~= 0
    local level = relative and "relative" or "value"
    if v.release then
        r[relative and "relative_release" or "release"] = true
    elseif #v.steps == 1 then
        r[level] = shown(v.steps[1].level)
    else
        r.steps = r.steps or Json.array({})
        for i, s in ipairs(v.steps) do
            r.steps[i] = r.steps[i] or {}
            r.steps[i][level] = shown(s.level)
            r.steps[i].preset = r.steps[i].preset or Preset.label(ctx, s.integrated, s.preset)
        end
        r.speed = r.speed or v.speed
    end
    local preset = Preset.label(ctx, v.link, v.preset)
    if not relative then r.preset = preset elseif preset ~= r.preset then r.relative_preset = preset end
end

-- A table of values as it goes into an answer, in channel order. The two values of a channel are one
-- row, unless something else about them is different.
--   more: function(row, ui, v) that adds to a row
local function rowsOf(ctx, rows, more)
    local out, last = {}, {}
    for _, ui in ipairs(sortedKeys(rows)) do
        local v, c = rows[ui], Channel.info(ctx, ui)
        local r = { sf = c.sf, fixture = c.fixture, name = c.name, attribute = c.attribute, fade = valueTime(v.fade), delay = valueTime(v.delay),
            recipe = v.cooked or nil }
        if more then more(r, ui, v) end
        local text = Json.encode(r)
        if last.channel == c.ui and last.text == text then
            r = last.row
        else
            out[#out + 1], last = r, { channel = c.ui, text = text, row = r }
        end
        valueOut(ctx, r, ui, v)
        ctx:work(3)
    end
    return out
end

local function rowsOut(ctx, rows, more)
    local out = Json.array(rowsOf(ctx, rows, more))
    for i, r in ipairs(out) do out[i] = Json.raw(Json.encode(r)) end
    return out
end

-- For rowsOut: whose value it is.
local function ownerOut(ctx)
    return function(r, ui, v)
        r.active = v.active
        r.owner, r.user = Prog.owner(ctx, ui, v)
    end
end


-- ---- state ------------------------------------------------------------------

operation("hello", "off", "the greeting", function()
    return {
        version = VERSION, protocol = PROTOCOL, instance = Station.visit(), mode = Mode.get(),
        started = G.startedText, ignored_at_start = G.ignoredAtStart,
        user = Station.user(), station = Station.network("HostName"), showfile = Station.network("ShowFile"),
    }
end)

operation("status", "off", "the status", function(ctx)
    local mode = Mode.get()
    local lease
    if G.lease and os.time() - G.lease.at < LEASE_SECONDS then
        lease = { client = G.lease.name, yours = G.lease.client == ctx.clientId, values_set = G.lease.dirty }
    end
    local out = {
        version = VERSION, protocol = PROTOCOL, started = G.startedText,
        mode = mode, showfile = Station.network("ShowFile"), environment = Prog.environment(),
        user = Station.user(), station = Station.network("HostName"),
        ignored_at_start = G.ignoredAtStart, last_change = G.lastChange, live_programmer = lease,
        requests = G.requests, folder = Files.dir, setup_unlocked = Setup.allowed(),
    }
    if Preview.journal() then
        out.needs_recovery = G.needsRecovery or "an edit was interrupted"
    end
    local ok, b = pcall(Backup.sequence, ctx)
    if ok and b then out.backup_sequence = b.no out.backups = math.max(0, #Seq.cues(b) - 1) end
    local okSave, need = pcall(function() return NeedShowSave() end)
    if okSave and need ~= nil then out.unsaved_changes = need == true end
    local problem = Profile.problem()
    if problem then ctx:warn(problem) end
    return out
end)

operation("whoami", "off", "the user", function(ctx)
    local out = { unavailable = Json.array({}) }
    local function read(key, fn)
        local ok, v = pcall(fn)
        if ok and v ~= nil and trim(v) ~= "" then out[key] = trim(v) else out.unavailable[#out.unavailable + 1] = key end
    end
    read("user", Station.user)
    read("profile", function() return CurrentProfile().name end)
    read("station", function() return Station.network("HostName") end)
    read("session", function() return Station.network("Session") end)
    read("session_status", function() return Station.network("Status") end)
    read("showfile", function() return Station.network("ShowFile") end)
    read("host_type", function() return HostType() end)
    read("console_version", function() return Version() end)
    read("environment", Prog.environment)
    out.mode = Mode.get()
    out.users, out.profile_shared_with = Profile.users()
    for _, key in ipairs({ "users", "profile_shared_with" }) do
        if not out[key] then out.unavailable[#out.unavailable + 1] = key end
    end
    local problem = Profile.problem()
    if problem then ctx:warn(problem) end
    return out
end)

operation("request.status", "off", "the lookup", function(_, a)
    local id = tostring(a.id or "")
    local e = Ledger.find(id)
    if not e then return { found = false, id = id, forgotten = Ledger.isForgotten(id) or nil, records_since = G.ledger.since } end
    return { found = true, id = id, state = e.state, op = e.op, dry_run = e.dry_run, reply = e.reply }
end)


-- ---- objects ----------------------------------------------------------------

local MAX_CHILDREN = 1000

-- Asking for a cell of something that does not exist freezes the console, see Obj.at. So a number
-- with a dot only gets through behind one of these words, or behind Fixture when it exists. The console
-- also takes words that are cut short, "Seq" for example.
local DOTS = { "attribute", "cue", "datapool", "dmxaddress", "dmxuniverse", "filter", "fixturetype", "generator", "group", "image", "layout", "macro",
    "master", "page", "part", "patch", "plugin", "preset", "programmer", "quickey", "root", "selection", "sequence", "stage", "subfixture", "timecode",
    "universal", "user", "userprofile", "view", "viewbutton", "world" }
local NO_DOTS = { "channel", "executor", "fixture", "houselights", "marker", "media", "multipatch" }

local function startsOne(list, word)
    for _, name in ipairs(list) do if name:sub(1, #word) == word then return true end end
    return false
end

-- One object by its address as typed on the command line. Thru has short forms ("T"), so outside
-- of quotes only plain words, numbers and dots get through.
local RANGE = { t = true, th = true, thr = true, thru = true }
local function objectAt(address)
    if type(address) ~= "string" or trim(address) == "" then fail("bad_argument", "An object address is needed, for example \"Sequence 1\".") end
    address = trim(address)
    local bare = lower(address:gsub('"[^"]*"', " 0 "):gsub("'[^']*'", " 0 "))
    local range = address:find("[;*" .. CONTROL .. "]") or bare:find("[^a-z0-9 ._]")
    for word in bare:gmatch("[a-z]+") do range = range or RANGE[word] end
    if range then
        fail("bad_argument", "Give the address of one object, without Thru, + or *, and put names in quotes, for example Sequence \"Main Show\". A range can hang the console.")
    end
    local word = ""
    for name, number in bare:gsub(" *%. *", "."):gmatch("([a-z]*) *([0-9.]*)") do
        if name ~= "" then word = name end
        if number:find(".", 1, true) and word ~= "" and (startsOne(NO_DOTS, word) or not startsOne(DOTS, word)) then
            local h = word == "fixture" and Fixture.at(number)
            if h and bare:match("^fixture *([0-9.]+)$") == number then return h end
            if not h then
                if word == "fixture" then
                    fail("not_found", "There is no object at \"" .. address .. "\". A cell is only found by its numbers, for example Fixture 201.1.")
                end
                fail("bad_argument", "I do not pass \"" .. address .. "\" on, because the console can hang when it looks for something like that. "
                    .. "Write the words in full. An executor is Page 1.201, and a cell is Fixture 201.1.")
            end
        end
    end
    local h = Obj.at(address)
    if h then return h end
    fail("not_found", "There is no object at \"" .. address .. "\".")
end

-- The name of an object, nil for a cue that has none and is only called "Cue 2".
local function nameOf(h)
    local class = Obj.class(h)
    if class == "Cue" or class == "Part" then return Cue.name(h) end
    return Obj.name(h)
end

local function childList(ctx, h)
    local out = Json.array({})
    local children = Obj.children(h)
    for i, c in ipairs(children) do
        if i > MAX_CHILDREN then break end
        local no = Obj.no(c)
        if Obj.class(c) == "Cue" and no then no = no / 1000 end
        out[#out + 1] = { no = no, name = nameOf(c), class = Obj.class(c) }
        ctx:work(3)
    end
    return out, #children
end

operation("obj.query", "read", "the query", function(_, a)
    local h = objectAt(a.address)
    return { name = nameOf(h), class = Obj.class(h), addr = Obj.addr(h), child_count = #Obj.children(h) }
end)

operation("obj.children", "read", "the query", function(ctx, a)
    local list, n = childList(ctx, objectAt(a.address))
    return { children = list, child_count = n }
end)

-- Cue timing, names and commands are properties of part 0, not of the cue.
local function readProperty(h, name)
    local v = Obj.text(h, name)
    if v ~= nil and v ~= "" then return v end
    if Obj.class(h) == "Cue" then
        local p = Cue.part(h, 0)
        local w = p and Obj.text(p, name)
        if w ~= nil then return w, "Part 0" end
    end
    return v
end

operation("obj.get", "read", "the query", function(_, a)
    local name = trim(a.property or "")
    if not name:match("^[A-Za-z0-9_ ]+$") then fail("bad_argument", "The property name is not valid.") end
    local h = objectAt(a.address)
    local v, from = readProperty(h, name)
    if v == nil then fail("not_found", "\"" .. a.address .. "\" has no property " .. name .. ". ma3_get_all_properties lists what it has.") end
    return { value = v, from = from }
end)

local function allProperties(ctx, h)
    local out = {}
    local ok, n = pcall(function() return h:PropertyCount() end)
    for i = 0, (ok and tonumber(n) or 0) - 1 do
        local okName, name = pcall(function() return h:PropertyName(i) end)
        if okName and name then
            local v = Obj.text(h, name)
            if v ~= nil then out[tostring(name):upper()] = v end
        end
        ctx:work(2)
    end
    return out
end

operation("obj.props", "read", "the query", function(ctx, a)
    local h = objectAt(a.address)
    local out = { properties = allProperties(ctx, h) }
    if Obj.class(h) == "Cue" then
        local p = Cue.part(h, 0)
        if p then out.part_0 = allProperties(ctx, p) end
    end
    return out
end)


-- ---- fixtures ---------------------------------------------------------------

operation("fix.list", "read", "the list", function(ctx, a)
    local out, cells = Json.array({}), {}
    local n = Fixture.count()
    for i = 0, n - 1 do
        local f = Fixture.info(ctx, i)
        if f.parentFid then cells[f.parentFid] = (cells[f.parentFid] or 0) + 1 end
        if a.cells or not f.parentFid then
            out[#out + 1] = { fid = f.fid, cid = f.cid, name = f.name, patch = f.patch, patch_index = i,
                cell_of = f.parentFid, cell = f.parentFid and f.cell or nil }
        end
        ctx:work(3)
    end
    for _, f in ipairs(out) do if f.fid then f.cells = cells[f.fid] end end
    return { fixtures = out, total_count = #out }
end)

operation("fix.attrs", "read", "the list", function(ctx, a)
    local fid = integer(a.fixture, "The fixture ID", 0, 999999999)
    local sf = Fixture.find(fid)
    local seen, out = {}, Json.array({})
    for _, i in ipairs(sortedKeys(Fixture.family(ctx, { [sf] = true }))) do
        for _, ui in ipairs(Channel.list(ctx, i)) do
            local name = Channel.info(ctx, ui).attribute
            local e = seen[name]
            if not e then
                e = { name = name, ui_index = ui }
                seen[name] = e
                out[#out + 1] = e
            end
            if i ~= sf then e.cells = (e.cells or 0) + 1 end
            ctx:work(2)
        end
    end
    return { fixture_id = fid, patch_index = sf, attributes = out }
end)

local function attributeIndex(name)
    if type(name) ~= "string" or not name:match("^[A-Za-z0-9_ %-%.]+$") then
        fail("bad_argument", "\"" .. tostring(name) .. "\" is not an attribute name.")
    end
    local ok, i = pcall(function() return GetAttributeIndex(name) end)
    if not ok or i == nil then
        fail("not_found", "There is no attribute \"" .. name .. "\" in this show. ma3_list_attributes shows what a fixture has.")
    end
    return i
end

-- The channels that a fixture ID stands for when an attribute is set, see Channel.reached.
local function channelsFor(ctx, a)
    local fid, index = integer(a.fixture, "The fixture ID", 0, 999999999), attributeIndex(a.attribute)
    local sf = Fixture.find(fid)
    local list = Channel.reached(ctx, sf, index)
    if #list == 0 then fail("not_found", "Fixture " .. fid .. " has no attribute " .. a.attribute .. ".") end
    return list, sf, index
end

-- DMX level of each channel of a (sub)fixture, in percent, by attribute.
local function outputOf(ctx, sf, out)
    local okI, indices = pcall(function() return GetRTChannels(sf, false) end)
    local okH, handles = pcall(function() return GetRTChannels(sf, true) end)
    if not okI or type(indices) ~= "table" or not okH or type(handles) ~= "table" then return false end
    local all = true
    for i, rt in ipairs(indices) do
        local okR, info = pcall(function() return GetRTChannel(rt) end)
        local universe, address = tostring(Obj.text(handles[i], "Coarse") or ""):match("^(%d+)%.(%d+)$")
        if okR and type(info) == "table" and tonumber(info.ui_index_first) and universe then
            local okV, level = pcall(function() return GetDMXValue(tonumber(address), tonumber(universe), true) end)
            if okV and tonumber(level) then
                local name = Channel.info(ctx, tonumber(info.ui_index_first)).attribute
                if out[name] == nil then out[name] = round(level) end
            else
                all = false
            end
        end
        ctx:work(3)
    end
    return all
end

operation("fix.attr", "read", "the query", function(ctx, a)
    local list, sf, index = channelsFor(ctx, a)
    local f, ui = Fixture.info(ctx, sf), list[1]
    local c = Channel.info(ctx, ui)
    local out = { fixture_id = f.fid, fixture_name = f.name, patch = f.patch, patch_index = sf, attribute = a.attribute, attribute_index = index,
        ui_channel_index = ui, cell = c.sf ~= sf and c.fixture or nil, in_programmer = false }
    local rows = {}
    local d = Prog.read(rows, ui)
    for _, place in ipairs(sortedKeys(rows)) do
        local v = rows[place]
        local p = out.programmer or { active = v.active }
        out.in_programmer, out.programmer = true, p
        p.owner, p.user = Prog.owner(ctx, place, v)
        local relative = place ~= ui
        p[relative and "relative_preset" or "preset"] = Preset.label(ctx, v.link, v.preset)
        for i, s in ipairs(v.steps) do
            local step = p["step" .. i] or {}
            p["step" .. i] = step
            step[relative and "relative" or "absolute"] = shown(s.level)
            if not relative then step.absolute_value = d[i] and tonumber(d[i].absolute_value) or nil end
        end
    end
    local levels = {}
    if outputOf(ctx, c.sf, levels) or next(levels) then out.dmx_output_percent = levels[c.attribute] end
    return out
end)

operation("fix.status", "read", "the query", function(ctx, a)
    local fid = integer(a.fixture, "The fixture ID", 0, 999999999)
    local sf = Fixture.find(fid)
    local f = Fixture.info(ctx, sf)
    local out = { fixture_id = fid, name = f.name, patch = f.patch, patch_index = sf, selected = false,
        in_programmer = false, programmer_values = {}, output_values = {} }
    for _, i in ipairs(Selection.list()) do if i == sf then out.selected = true end end
    local complete, theirs = true, {}
    for _, i in ipairs(sortedKeys(Fixture.family(ctx, { [sf] = true }))) do
        local prefix = i ~= sf and (tostring(Fixture.info(ctx, i).cell or i) .. ".") or ""
        for _, ui in ipairs(Channel.list(ctx, i)) do
            local rows, value = {}, {}
            Prog.read(rows, ui)
            for _, place in ipairs(sortedKeys(rows)) do
                valueOut(ctx, value, place, rows[place])
                local owner, user = Prog.owner(ctx, place, rows[place])
                if owner == "not ours" then theirs[user] = true end
            end
            if next(rows) ~= nil then
                out.in_programmer = true
                local plainValue = countKeys(value) == 1 and value.value -- just a number, as long as there is nothing else to say
                out.programmer_values[prefix .. Channel.info(ctx, ui).attribute] = plainValue or value
            end
            ctx:work(2)
        end
        local levels = {}
        complete = outputOf(ctx, i, levels) and complete
        for name, level in pairs(levels) do out.output_values[prefix .. name] = level end
    end
    if next(theirs) ~= nil then ctx:warn("Some of the programmer values belong to another user: " .. table.concat(sortedKeys(theirs), ", ") .. ".") end
    if not complete then out.note = "Some output levels are missing because this station has no access to the DMX universe." end
    return out
end)

operation("group.list", "read", "the list", function(ctx)
    local ok, pool = pcall(function() return DataPool().Groups end)
    if not ok or not pool then fail("unreadable", "The groups cannot be read.") end
    local out = Json.array({})
    for _, h in ipairs(Obj.children(pool)) do
        out[#out + 1] = { no = Obj.no(h), name = Obj.name(h) }
        ctx:work(2)
    end
    table.sort(out, function(x, y) return (x.no or 0) < (y.no or 0) end)
    return { groups = out, total_count = #out }
end)


-- ---- presets ----------------------------------------------------------------

operation("preset.list", "read", "the list", function(ctx, a)
    local out = Json.array({})
    local want = a.pool ~= nil and lower(trim(a.pool)) or nil
    for _, p in ipairs(Preset.pools()) do
        local no, name = Obj.no(p), Obj.name(p)
        if not want or want == tostring(no) or want == lower(name or "") then
            for _, h in ipairs(Obj.children(p)) do
                out[#out + 1] = { preset = tostring(no) .. "." .. tostring(Obj.no(h)), name = Obj.name(h), pool = name }
                ctx:work(3)
            end
        end
    end
    return { presets = out, total_count = #out }
end)

operation("preset.usage", "read", "the search", function(ctx, a)
    local preset = Preset.resolve(a.preset)
    local out, cueCount = Json.array({}), 0
    local list = {}
    if a.sequence ~= nil then
        list[1] = Seq.resolve(ctx, a.sequence)
    else
        for _, h in ipairs(Obj.children(Seq.pool(ctx))) do
            if Obj.name(h) ~= BACKUP_SEQUENCE_NAME then list[#list + 1] = { no = Obj.no(h), h = h, name = Obj.name(h) } end
        end
    end
    for i, seq in ipairs(list) do
        ctx.step = "sequence " .. i .. " of " .. #list
        for _, c in ipairs(Seq.cues(seq)) do
            cueCount = cueCount + 1
            for _, p in ipairs(Cue.values(ctx, c.h)) do
                local fixtures, n = {}, 0
                for ui, v in pairs(p.rows) do
                    if Value.presets(v)[preset.addr] then
                        n = n + 1
                        local label = Channel.info(ctx, ui).fixture
                        if label ~= nil then fixtures[tostring(label)] = true end
                    end
                end
                if n > 0 then
                    local names = Json.array({})
                    for _, f in ipairs(sortedKeys(fixtures)) do names[#names + 1] = tonumber(f) or f end
                    out[#out + 1] = { sequence = seq.no, sequence_name = seq.name, cue = cueText(c.k), cue_name = Cue.name(c.h),
                        part = p.no, values = n, fixtures = names }
                end
            end
        end
    end
    return { preset = preset.ref, name = preset.name, used_in = out, cues_searched = cueCount }
end)


-- ---- sequences and cues -----------------------------------------------------

local function sequenceHead(seq)
    return { sequence = seq.no, sequence_name = seq.name, selected_sequence = seq.selected or nil }
end

operation("seq.overview", "read", "the overview", function(ctx, a)
    local seq = Seq.resolve(ctx, a.sequence)
    local out = sequenceHead(seq)
    out.name = seq.name
    out.priority = Obj.text(seq.h, "Priority")
    if not Seq.tracks(seq) then out.tracking = false end
    local playing, k, name = Seq.playing(ctx, seq)
    out.is_playing = playing
    if playing and k then out.current_cue, out.current_cue_name = cueText(k), name end
    local cues = Seq.cues(seq)
    out.cue_count = #cues
    out.cues = Json.array({})
    local from, to = a.from and cueNumber(a.from) or 0, a.to and cueNumber(a.to) or math.huge
    if from > to then fail("bad_argument", "from_cue is higher than to_cue.") end
    for _, c in ipairs(cues) do
        if c.k >= from and c.k <= to then
            local props = Cue.props(c.h)
            local main = props.parts[1] or {}
            local own = false
            for _, p in ipairs(Cue.parts(c.h)) do own = own or Cue.ownData(p.h) == true end
            out.cues[#out.cues + 1] = {
                cue = cueText(c.k), k = c.k, name = props.name, trigger = props.trigger_type,
                trigger_time = props.trigger_time ~= 0 and props.trigger_time or nil,
                fade_in = main.fade_in, fade_out = main.fade_out, delay_in = main.delay_in ~= 0 and main.delay_in or nil,
                delay_out = main.delay_out ~= 0 and main.delay_out or nil, command = main.command, release = props.release, ["break"] = props["break"],
                part_count = #props.parts > 1 and #props.parts or nil, has_values = own, print = { props = Cue.propsPrint(props) },
            }
            ctx:work(20)
        end
    end
    out.shown = #out.cues
    return out
end)

operation("seq.status", "read", "the query", function(ctx, a)
    local seq = Seq.resolve(ctx, a.sequence)
    local out = sequenceHead(seq)
    out.name = seq.name
    for _, p in ipairs({ "Priority", "Master", "Speed", "Rate" }) do out[lower(p)] = Obj.text(seq.h, p) end
    local playing, k, name = Seq.playing(ctx, seq)
    out.is_playing = playing
    if k then out.current_cue, out.current_cue_name = cueText(k), name end
    local ok, level = pcall(function() return seq.h:GetFader({ token = "FaderMaster" }) end)
    if ok then out.fader_master = round(tonumber(level)) end
    return out
end)

operation("seq.current", "read", "the query", function(ctx, a)
    local seq = Seq.resolve(ctx, a.sequence)
    local out = sequenceHead(seq)
    local playing, k, name = Seq.playing(ctx, seq)
    out.is_playing = playing
    out.cue_count = #Seq.cues(seq)
    if playing then
        out.current_cue, out.current_cue_name = k and cueText(k), name
    else
        -- The console keeps naming the last cue after Off.
        local last = Seq.lastCue(seq.h)
        if last and Obj.no(last) > 0 then out.last_cue, out.last_cue_name = cueText(math.floor(Obj.no(last) + 0.5)), Cue.name(last) end
    end
    return out
end)

-- The fingerprints for the client. The one of the values only when it was shown all of them:
-- otherwise it could overwrite something that it does not know.
local function printOf(snap, shown) return { props = snap.print.props, values = shown and snap.print.values or nil } end

operation("cue.contents", "read", "the query", function(ctx, a)
    local seq, k = Seq.resolve(ctx, a.sequence), cueNumber(a.cue)
    local h = Cue.need(seq, k)
    local snap = Cue.snapshot(ctx, h)
    local out = sequenceHead(seq)
    out.cue, out.k, out.name = cueText(k), k, snap.props.name
    out.trigger_type, out.trigger_time = snap.props.trigger_type, snap.props.trigger_time
    for _, pair in ipairs(Cue.FLAGS) do out[pair[1]] = snap.props[pair[1]] end
    out.parts = Json.array({})
    local main
    for i, p in ipairs(snap.props.parts) do
        local v = snap.parts[i]
        p.value_count = v and v.count or nil
        p.duration = v and Obj.time(v.h, "Duration") or nil
        if a.part == nil or p.part == a.part then
            out.parts[#out.parts + 1] = p
            main = main or p
        end
    end
    if a.part ~= nil and not main then fail("not_found", Cue.address(seq, k) .. " has no part " .. tostring(a.part) .. ".") end
    for _, key in ipairs({ "fade_in", "fade_out", "delay_in", "delay_out", "snap_delay", "duration", "command", "tracking_distance" }) do
        out[key] = main and main[key] or nil
    end
    out.part = a.part
    out.part_count, out.has_parts = #snap.props.parts, #snap.props.parts > 1
    if not out.has_parts then out.parts = nil end -- it would say the same again
    out.value_count = snap.count
    if not snap.readable then
        out.note = "The console says that this cue holds values, but does not hand them out."
    elseif snap.count == 0 then
        out.note = "This cue holds no values of its own."
    end
    out.print = printOf(snap, snap.count == 0 and snap.readable)
    return out
end)

operation("cue.values", "read", "the query", function(ctx, a)
    local seq, k = Seq.resolve(ctx, a.sequence), cueNumber(a.cue)
    local h = Cue.need(seq, k)
    local snap = Cue.snapshot(ctx, h)
    local out = sequenceHead(seq)
    out.cue, out.k, out.name, out.print = cueText(k), k, snap.props.name, printOf(snap, a.part == nil or #snap.parts == 1)
    out.parts = Json.array({})
    out.value_count = snap.count
    for _, p in ipairs(snap.parts) do
        if a.part == nil or p.no == a.part then
            out.parts[#out.parts + 1] = { part = p.no, rows = rowsOut(ctx, p.rows), readable = p.readable }
            if not p.readable then ctx:warn("The console says part " .. p.no .. " holds values but does not hand them out.") end
        end
    end
    if a.part ~= nil and #out.parts == 0 then fail("not_found", Cue.address(seq, k) .. " has no part " .. tostring(a.part) .. ".") end
    if a.tracked then
        ctx.step = "reading earlier cues"
        local rows, from, book = {}, {}, Book.open(ctx, seq)
        for ui, t in pairs(Book.look(ctx, book, k)) do
            if t.k < k and not t.v.unknown then rows[ui], from[ui] = t.v, t.k end
        end
        out.tracked = rowsOut(ctx, rows, function(r, ui) r.from_cue = cueText(from[ui]) end)
        if book.notes.strange and book.notes.strange < k then
            ctx:warn("Cue " .. cueText(book.notes.strange) .. " has a tracking distance that I cannot read. Its values are shown here, but they may end before this cue.")
        end
        if book.notes.unreadable and book.notes.unreadable < k then
            ctx:warn("Cue " .. cueText(book.notes.unreadable) .. " holds values that the console does not hand out, so other values may track in from there.")
        end
    end
    return out
end)


-- ---- executors --------------------------------------------------------------

local function executorAddress(a)
    return "Page " .. integer(a.page, "The page", 1, 9999, 1) .. "." .. integer(a.executor, "The executor", 1, 9999)
end

local function assignedTo(exec)
    local ok, h = pcall(function() return exec:GetAssignedObj() end)
    return ok and h or nil
end

operation("exec.list", "read", "the list", function(ctx, a)
    local page = integer(a.page, "The page", 1, 9999, 1)
    local h = Obj.at("Page " .. page)
    if not h then fail("not_found", "Page " .. page .. " does not exist.") end
    local out = Json.array({})
    for _, e in ipairs(Obj.children(h)) do
        local row = { no = Obj.no(e), name = Obj.name(e) }
        local target = assignedTo(e)
        if target then
            row.assigned_name, row.assigned_class, row.assigned_no = Obj.name(target), Obj.class(target), Obj.no(target)
            row.is_running = Seq.runs(e) or Seq.runs(target)
        end
        if row.assigned_class or row.name then out[#out + 1] = row end
        ctx:work(5)
    end
    return { page = page, executors = out, executor_count = #out }
end)


-- ---- DMX --------------------------------------------------------------------

operation("dmx.universe", "read", "the query", function(_, a)
    local universe = integer(a.universe, "The universe", 1, 1024, 1)
    local ok, t = pcall(function() return GetDMXUniverse(universe, true) end)
    if not ok or type(t) ~= "table" then fail("unreadable", "Universe " .. universe .. " cannot be read; this station may have no access to it.") end
    local values = {}
    for address, level in pairs(t) do
        if type(address) == "number" and tonumber(level) and level > 0 then values[tostring(address)] = round(level) end
    end
    return { universe = universe, values = values }
end)

operation("dmx.value", "read", "the query", function(_, a)
    local universe, address = integer(a.universe, "The universe", 1, 1024, 1), integer(a.address, "The address", 1, 512)
    local ok, v = pcall(function() return GetDMXValue(address, universe, true) end)
    if not ok or v == nil then fail("unreadable", "Universe " .. universe .. " cannot be read; this station may have no access to it.") end
    return { universe = universe, address = address, value_percent = v }
end)

-- What is on stage, for the check on a real console (ma3_mcp/test_endpoints.py): where the output of each channel
-- comes from, and the DMX levels as far as this station has some. { ["Dimmer of fixture 1"] = text, ["DMX 1.12"] =
-- level }.  Second result: how many channels tell that at all
local function outputNow(ctx, universes)
    local out, readable = {}, 0
    for channel = 0, Channel.count() do
        if pcall(function() assert(GetRTChannel(GetUIChannel(channel).rt_index).info) end) then readable = readable + 1 end
        for _, ui in ipairs({ channel, channel + Value.RELATIVE }) do
            local source, c = Channel.source(ui), Channel.info(ctx, ui)
            if source then
                out[c.attribute .. " of fixture " .. tostring(c.fixture) .. (ui % 1 ~= 0 and " (relative)" or "")] = tostring(Obj.class(source)) .. " " .. tostring(Obj.addr(source))
            end
        end
        ctx:work(3)
    end
    for _, universe in ipairs(type(universes) == "table" and universes or {}) do
        local ok, levels = pcall(function() return GetDMXUniverse(universe, true) end)
        for address, level in pairs(ok and type(levels) == "table" and levels or {}) do
            if tonumber(address) and (tonumber(level) or 0) > 0 then out["DMX " .. universe .. "." .. address] = round(level) end
        end
    end
    return out, readable
end

operation("output.read", "read", "the query", function(ctx, a)
    local out, readable = outputNow(ctx, a.universes)
    return { output = out, readable = readable }
end)


-- ---- change log -------------------------------------------------------------

operation("log.read", "read", "the change log", function(ctx, a)
    local limit = integer(a.limit, "The limit", 1, 500, 20)
    local out = Json.array({})
    local newest, total = Log.newest(ctx, limit)
    for i, change in ipairs(newest) do
        out[i] = {}
        for key, v in pairs(change) do out[i][key] = v end
        for _, key in ipairs({ "written", "taken_back", "to_take_back" }) do -- without the long lists for the undo
            local short = out[i][key] and Json.array({})
            for j, w in ipairs(out[i][key] or {}) do short[j] = { cue = w.cue, why = w.why, values = w.values } end
            out[i][key] = short
        end
    end
    return { changes = out, total = total, file = Files.changes, showfile = Station.network("ShowFile") }
end)


-- ---- the live programmer ----------------------------------------------------

local LIVE = "These values are on stage now, because this uses the live programmer. Clear them with ma3_clear_programmer as soon as they are stored."
local TAKE_BACK = " Some of the values may be on stage already. ma3_clear_programmer takes them back; it works in every mode."
local ONLY_ONE = "MA3 keeps only one value for each channel, the one that was set last"

local function needNormal()
    local env = Prog.environment()
    if env ~= nil and env ~= "Normal" then
        fail("in_preview", "This station is in " .. env .. ", so this would not go to the live programmer. Nothing was changed. "
            .. "Leave it first (ma3_recover after an interrupted edit, otherwise " .. env .. " Off at the console).")
    end
    Profile.check()
end

-- Patch indices as a set.
local function setOf(list)
    local set = {}
    for _, sf in ipairs(list) do set[sf] = true end
    return set
end

local function union(a, b)
    local out = {}
    for key in pairs(a) do out[key] = true end
    for key in pairs(b) do out[key] = true end
    return out
end

-- All channels of these (sub)fixtures, as a set.
local function channelsOn(ctx, set)
    local out = {}
    for sf in pairs(set) do
        for _, ui in ipairs(Channel.list(ctx, sf)) do out[ui] = true end
        ctx:work(1)
    end
    return out
end

-- What the programmer shows on these channels, as a table of values.
local function rowsOn(ctx, channels)
    local rows = {}
    for channel in pairs(channels) do
        Prog.read(rows, channel)
        ctx:work(1)
    end
    return rows
end

-- Finds the channels that these values are for, and returns all of them as a set.
--   list:   the selected (sub)fixtures;  text: what to call them in a message
--   values: list of { name, value }. Each one gets "channels", a set
local function targetsOf(ctx, list, values, text)
    local targets = {}
    for _, w in ipairs(values) do
        local index = attributeIndex(w.name)
        w.channels = {}
        for _, sf in ipairs(list) do
            for _, ui in ipairs(Channel.reached(ctx, sf, index)) do w.channels[ui], targets[ui] = true, true end
            ctx:work(2)
        end
        if next(w.channels) == nil then
            fail("nothing_applied", "None of the fixtures in " .. text .. " has " .. w.name .. ". ma3_list_attributes shows what a fixture has.")
        end
    end
    return targets
end

-- The others of the same activation groups. A command for Pan also activates Tilt, and a store would
-- take that along without anybody having asked for it.   channels, reach: sets of channels
local function relatedTo(ctx, channels, reach)
    local groups, out = {}, {}
    for ui in pairs(channels) do
        local group = Channel.group(ctx, ui)
        if group then groups[group] = true end
    end
    for ui in pairs(next(groups) ~= nil and reach or {}) do
        local group = not channels[ui] and Channel.group(ctx, ui)
        if group and groups[group] then out[ui] = true end
        ctx:work(1)
    end
    return out
end

-- For an answer: attribute names of these channels, without those that have a value in the second
-- table. nil for none.
local function attributesOf(ctx, channels, without)
    local names = {}
    for ui in pairs(channels) do
        if not (without[ui] or without[ui + Value.RELATIVE]) then names[Channel.info(ctx, ui).attribute] = true end
    end
    return next(names) ~= nil and Json.array(sortedKeys(names)) or nil
end

local function setAttribute(ctx, name, value)
    local level = string.format("%.4f", value):gsub(",", ".")
    ctx:cmd('Attribute "' .. name .. '" At Absolute Percent ' .. level)
end

-- Tells when values that were set through this server are not in the programmer any more, as a
-- sentence. nil when all of them are there.   rows: what the programmer shows
local function lostOnes(ctx, rows)
    local n, users = 0, {}
    for ui, mine in pairs(G.ours or {}) do
        local owner, user = nil, nil
        if rows[ui] then owner, user = Prog.owner(ctx, ui, rows[ui]) end
        if not mine.stored and (not rows[ui] or owner == "not ours") then n, users[user or "somebody else"] = n + 1, true end
    end
    if n == 0 then return nil end
    return (n == 1 and "One value that you set is" or n .. " values that you set are") .. " gone, because " .. table.concat(sortedKeys(users), " and ")
        .. " set or cleared the same channels after you. " .. ONLY_ONE .. "."
end

-- Who else has values on these channels in the live programmer. Setting one of them takes it away from
-- that user, and it does not come back when we clear ours. Returns nil when nobody has, otherwise a
-- text: "Operator has 3 values on these channels in the programmer, for example Pan of fixture 2". The
-- second result tells whether some of them are relative ones.   what: "channels" or "fixtures"
local function othersOn(ctx, channels, what)
    local n, users, example, relative = 0, {}, nil, false
    for ui, v in pairs(rowsOn(ctx, channels)) do
        local owner, user = Prog.owner(ctx, ui, v)
        if owner == "not ours" then
            n, users[user], example, relative = n + 1, true, example or Channel.info(ctx, ui), relative or ui % 1 ~= 0
        end
    end
    if n == 0 then return nil end
    return table.concat(sortedKeys(users), ", ") .. " has " .. (n == 1 and "a value" or n .. " values") .. " on these " .. what .. " in the programmer, for example "
        .. example.attribute .. " of fixture " .. tostring(example.fixture), relative
end

operation("sel.get", "read", "the query", function(ctx)
    local list, out = Selection.list(), Json.array({})
    for i, sf in ipairs(list) do
        local f = Fixture.info(ctx, sf)
        out[i] = { fid = f.fid, cid = f.cid, name = f.name, patch_index = sf, cell_of = f.parentFid, cell = f.parentFid and f.cell or nil }
        ctx:work(3)
    end
    return { count = #list, fixtures = out, environment = Prog.environment() }
end)

operation("sel.set", "program", "the selection", function(ctx, a)
    needNormal()
    Prog.lease(ctx)
    local text = trim(a.fixtures or "")
    if text == "" or lower(text) == "clear" then
        ctx.summary = "Cleared the selection"
        Selection.clear(ctx)
        return { action = "cleared", count = 0 }
    end
    local terms = Selection.parse(text)
    Selection.verify(terms)
    ctx.summary = "Selected " .. text
    local list = Selection.apply(ctx, terms)
    if #list == 0 then fail("not_found", "\"" .. text .. "\" selects no fixtures.") end
    return { selection = text, count = #list }
end)

-- Every value in the programmer, whether the fixture is selected or not.
operation("prog.scan", "read", "the query", function(ctx)
    local scan = Prog.scan(ctx)
    local lost = lostOnes(ctx, scan.rows)
    if lost then ctx:warn(lost) end
    return { rows = rowsOut(ctx, scan.rows, ownerOut(ctx)), active = scan.active, channels_scanned = scan.channels,
        selection_count = #Selection.list(), environment = Prog.environment() }
end)

-- What the console says about the values it shows, without any interpretation. Only for the check
-- on a real console (ma3_mcp/test_endpoints.py).
operation("prog.raw", "read", "the query", function(ctx)
    local function fields(t)
        local out = {}
        for key, v in pairs(type(t) == "table" and t or {}) do
            if type(key) == "string" and type(v) ~= "table" then out[key] = Obj.is(v) and (Obj.addr(v) or "handle") or v end
        end
        return out
    end
    local rows, count = Json.array({}), 0
    for ui = 0, Channel.count() do
        local shown = {}
        local d = Prog.read(shown, ui)
        if next(shown) ~= nil then
            count = count + 1
            local c, source = Channel.info(ctx, ui), Channel.source(ui)
            if count <= 100 then
                rows[count] = { channel = ui, fixture = c.fixture, attribute = c.attribute, value = fields(d), step = fields(d[1]),
                    source = source and tostring(Obj.class(source)) .. " " .. tostring(Obj.addr(source)) or nil }
            end
        end
        ctx:work(1)
    end
    return { environment = Prog.environment(), count = count, rows = rows }
end)

operation("prog.value", "read", "the query", function(ctx, a)
    local list, sf = channelsFor(ctx, a)
    local out = { fixture = Fixture.info(ctx, sf).fid, attribute = a.attribute, in_programmer = false }
    for _, ui in ipairs(list) do
        local rows, c = {}, Channel.info(ctx, ui)
        Prog.read(rows, ui)
        for _, place in ipairs(sortedKeys(rows)) do
            out.in_programmer = true
            ownerOut(ctx)(out, place, rows[place])
            valueOut(ctx, out, place, rows[place])
        end
        if out.in_programmer then
            out.cell = c.sf ~= sf and c.fixture or nil
            break
        end
    end
    return out
end)

-- Works in every mode: an agent that was stopped can still take its values off the stage.
local function clearLive(ctx)
    ctx.summary = "Cleared the live programmer"
    needNormal()
    Prog.lease(ctx, true)
    ctx.cleaning = true
    local mine, n = {}, 0
    for ui, v in pairs(Prog.scan(ctx).rows) do
        if Prog.owner(ctx, ui, v) == "ours" then mine[ui], n = v, n + 1 end
    end
    ctx:cmd("ClearAll", true)
    -- The output follows a frame or two later, and with it the answer to whose values these are.
    local scan, left
    ctx:waitFor(1, function()
        scan, left = Prog.scan(ctx), 0
        for ui, v in pairs(mine) do
            local now = scan.rows[ui]
            if now and Value.identical(v, now) and Prog.owner(ctx, ui, now) ~= "not ours" then left = left + 1 end
        end
        return left == 0
    end)
    local other = Station.problem()
    if left > 0 and not other then
        ctx:warn("MA3 said OK, but " .. (n == 1 and "the value that you set is" or (left == n and "all " or left .. " of the ") .. n .. " values that you set are") .. " still visible, exactly as before. "
            .. "Look at the programmer at the console.")
        return { cleared = "unknown", still_visible = scan.count }
    end
    -- ClearAll empties the programmer of this user, so what is still visible is somebody else's.
    -- Whoever used it is done with it, so another client need not wait.
    G.ours, G.lease = {}, nil
    if other then ctx:warn(other) end -- then these are the values of whoever logged in meanwhile
    return { cleared = true, still_visible = not other and scan.count or nil }
end
operation("prog.clear", "program", "clearing the programmer", clearLive, function() return true end)

-- Sets attributes on the selection of this user, on stage.
operation("prog.set", "program", "setting values", function(ctx, a)
    needNormal()
    local lease = Prog.lease(ctx)
    local wanted, what = {}, {}
    for i, pair in ipairs(a.values or {}) do
        attributeIndex(pair[1])
        wanted[i] = { name = pair[1], value = percent(pair[2], tostring(pair[1])) }
        what[i] = pair[1] .. " " .. plain(pair[2])
    end
    if #wanted == 0 then fail("bad_argument", "No values were given.") end
    ctx.summary = "Set " .. table.concat(what, ", ") .. " in the live programmer"
    if a.fixture ~= nil then
        local terms = Selection.parse("Fixture " .. integer(a.fixture, "The fixture ID", 0, 999999999))
        Selection.verify(terms)
        Selection.apply(ctx, terms)
    end
    local list = Selection.list()
    if #list == 0 then fail("nothing_selected", "No fixtures are selected. Call ma3_select first.") end

    local targets = targetsOf(ctx, list, wanted, "the selection")
    local related = relatedTo(ctx, targets, channelsOn(ctx, Fixture.reach(ctx, setOf(list))))
    local taken, relative = othersOn(ctx, targets, "channels")
    if relative then
        fail("in_use", taken .. ". Some of these are relative, and MA3 would add them to yours. Nothing was set. Ask the operator to clear them first.")
    elseif taken and not a.override then
        fail("in_use", taken .. ". " .. ONLY_ONE .. ", so yours would take theirs away for good, also after you clear yours. Nothing was set. "
            .. "Ask the operator; override=True goes on anyway.")
    end

    lease.dirty, ctx.touched = true, true
    G.ours = G.ours or {}
    local results, all, refused = Json.array({}), {}, {}
    local onStage = false -- whether anything of this may be in the programmer by now
    local ok, err = pcall(function()
        for _, w in ipairs(wanted) do
            local set, failed = {}, {}
            for _, ui in ipairs(sortedKeys(w.channels)) do
                Station.check() -- this goes to the programmer of whoever is logged in here
                -- Not with a command: that would also activate the others of the group, see targetsOf.
                local done = pcall(function() SetProgPhaser(ui, { { absolute = w.value } }) end)
                onStage = onStage or done
                local rows, c = {}, Channel.info(ctx, ui)
                Prog.read(rows, ui)
                local f, v = Fixture.info(ctx, c.sf), rows[ui]
                local fixture = f.parentFid or f.fid or ("index " .. c.sf) -- the cells of a fixture count as one
                if v and v.active and #v.steps == 1 and Value.near(v.steps[1].level, w.value) then
                    set[fixture], all[fixture], G.ours[ui] = true, true, v
                else
                    failed[fixture] = true
                end
                ctx:work(3)
            end
            if next(set) == nil then refused[#refused + 1] = w.name end
            results[#results + 1] = { attribute = w.name, value = w.value, fixtures_set = countKeys(set), not_confirmed = next(failed) and countKeys(failed) or nil }
        end
        if #refused > 0 then
            fail("not_applied", "MA3 did not set " .. table.concat(refused, ", ") .. " to a fixed value on any of the " .. #list
                .. " selected fixtures. Clear the programmer and look at it at the console.", { results = results })
        end
    end)
    if not ok then
        if type(err) == "table" and onStage then err.message = err.message .. TAKE_BACK end
        error(err, 0)
    end
    if taken then ctx:warn(taken:gsub(" has ", " had ", 1) .. ". " .. ONLY_ONE .. ", so these are gone now. Tell the operator.") end
    ctx:warn(LIVE)
    return { results = results, fixtures_set = countKeys(all), selection_count = #list, untouched = attributesOf(ctx, related, G.ours) }
end)


-- ---- storing ----------------------------------------------------------------

local function checkMode(mode)
    if mode ~= nil and mode ~= "merge" and mode ~= "overwrite" then fail("bad_argument", "mode must be merge or overwrite.") end
    return mode
end

local function checkEditable(seq, k)
    if seq.name == BACKUP_SEQUENCE_NAME then
        fail("bad_argument", "Sequence " .. seq.no .. " holds the backups of the cues that were changed here. Nothing was changed. Choose another sequence.")
    end
    if seq.h and Obj.locked(seq.h) then fail("object_locked", "Sequence " .. seq.no .. " is locked at the console. Nothing was changed.") end
    local h = seq.h and Cue.find(seq, k)
    if h and Obj.locked(h) then fail("object_locked", "Cue " .. cueText(k) .. " is locked at the console. Nothing was changed.") end
end

local function backupInfo(b)
    if not b then return nil end
    return { sequence = b.sequence, cue = cueText(b.cue) }
end

-- Tells when this cue is the next one to play.
local function noteNext(ctx, seq, k)
    local playing, current = Seq.playing(ctx, seq, true)
    local new = playing and current and current ~= k and Seq.goesOn(seq, current)
    if new and new.k == k then
        ctx:warn("Sequence " .. seq.no .. " is running in cue " .. cueText(current) .. ", so cue " .. cueText(k) .. " is the next one to play.")
    end
end

-- The properties of a cue as one flat list, so that each of them can be compared and put back
-- alone:  { trigger_type = "Time", trigger_time = 3, release = "Yes", ["0 name"] = "Intro",
-- ["0 fade_in"] = 2, ["0 fade_out"] = "CueTiming" }.  A time that is a text follows another time.
local function fieldsOf(props)
    local out = { trigger_type = props.trigger_type or "Go", trigger_time = props.trigger_time or 0 }
    for _, pair in ipairs(Cue.FLAGS) do out[pair[1]] = props[pair[1]] or "" end
    for _, p in ipairs(props.parts or {}) do
        local n = math.floor(p.part) .. " "
        out[n .. "name"] = Cue.given(p.name)
        for _, name in ipairs({ "command", "tracking_distance" }) do out[n .. name] = p[name] or "" end
        for _, pair in ipairs(Cue.TIMES) do out[n .. pair[1]] = p[pair[1]] or (p.linked and p.linked[pair[1]]) or 0 end
    end
    return out
end

local function sameField(a, b)
    if type(a) == "number" and type(b) == "number" then return Obj.sameTime(a, b) end
    return a == b
end

-- Names of these fields for messages, without the numbers of the parts.
local function namesOf(fields)
    local names, seen = {}, {}
    for _, key in ipairs(sortedKeys(fields)) do
        local name = key:gsub("^%d+ ", "")
        if not seen[name] then names[#names + 1], seen[name] = name, true end
    end
    return names
end

-- Names of the fields that differ.
local function fieldNames(a, b)
    local different = {}
    for key, v in pairs(a) do
        if b[key] ~= nil and not sameField(v, b[key]) then different[key] = v end
    end
    return namesOf(different)
end

-- A page of a cue from its parts and properties, see Book.   fields: see fieldsOf
local function pageWith(k, parts, fields)
    local function flag(name) return fields[name] ~= nil and fields[name] ~= "" and fields[name] or nil end
    local flags = { release = flag("release") ~= nil, breaks = flag("break"), duplicates = flag("allow_duplicates") ~= nil }
    for _, p in ipairs(parts) do flags[p.no] = flag(p.no .. " tracking_distance") end
    return Book.page(k, parts, flags)
end

-- The same from a snapshot, nil without one.
local function pageOf(k, snap) return snap and pageWith(k, snap.parts, fieldsOf(snap.props)) or nil end

-- Which of these values nobody will see, because a higher part of the cue has another one for the same
-- channel: how many, and the number of that part.
--   expected: see Edit.verify;  parts: the parts of the cue after the store
local function hiddenOnes(expected, no, parts)
    local n, by = 0, nil
    for ui, e in pairs(expected) do
        local top
        for _, p in ipairs(parts) do if p.no > no and p.rows[ui] then top = p end end
        if top and not e.optional and not Book.same(top.rows[ui], e.value) then n, by = n + 1, top.no end
    end
    return n, by
end

-- One cue or part that is stored, from the live programmer or in Preview:
--   k, part, mode, cueOnly, name, timing, trigger: what was asked for
--   what, where: "Dimmer 50 on Group 1" and "cue 5 part 1", for messages
--   live:      it comes from the live programmer
--   snap:      the cue before, nil for a new one;  backup: the copy of it
--   known:     whether the client knows what was in the cue
--   joins:     the entry before it in the same request created the cue, and this is one more part for
--              it. Both are one change.   entry: its change log entry
--   expected:  what has to be in the cue, see Edit.verify
--   removed:   channels that an overwrite takes out of the cue
--   edit:      what it does to the sequence, see Stage
--   hidden:    function(book) that tells the number of a higher part of the cue that would keep other values
--              for the same channels, or nil. They would win, see besides in Book. A second store takes them out
--   again:     function that puts the values into the programmer once more, for a second store. nil when
--              that is not possible
-- commit adds
--   after:     the cue as this edit left it;  entry: see above
--   behind:    cues behind it into which MA3 can write something by itself, see behindCue

-- What is known as soon as the values are.
local function setExpected(ctx, item, expected)
    item.expected, item.removed = expected, {}
    local rows, elsewhere = {}, {}
    for ui, e in pairs(expected) do rows[ui] = e.value end
    for _, p in ipairs(item.snap and item.snap.parts or {}) do
        local gone = p.no == item.part and (item.mode == "overwrite" and p.rows or Channel.displaced(ctx, p.rows, rows)) or {}
        for ui in pairs(p.rows) do
            if p.no ~= item.part then elsewhere[ui] = true elseif gone[ui] and not expected[ui] then item.removed[ui] = true end
        end
    end
    for ui in pairs(elsewhere) do item.removed[ui] = nil end
    function item.hidden(book)
        local page = Book.stored(ctx, book, item.k, item.part, item.mode, rows)
        local _, by = hiddenOnes(expected, item.part, page.parts)
        return not page.duplicates and by or nil
    end
    function item.edit(book)
        local page = Book.stored(ctx, book, item.k, item.part, item.mode, rows)
        if item.again and item.hidden(book) then
            local first = page
            page = Book.stored(ctx, Book.with(book, item.k, first), item.k, item.part, "merge", rows)
            page.taken = first.taken
        end
        local after = Book.with(book, item.k, page)
        return item.cueOnly and Book.cueOnly(ctx, book, after, item.k) or after
    end
end

-- What storing this would do to the stage now. The values can still be unknown.
--   more: see Stage.effect
local function storeEffect(ctx, seq, item, more)
    local planned, trigger = more and more.planned, nil
    if item.trigger or not (item.snap or (planned and planned[item.k])) then
        trigger = Edit.triggerAfter(seq, item.k, item.trigger)
    end
    local effect = Stage.effect(ctx, seq, { { k = item.k, touches = true, trigger = trigger, edit = item.edit } }, more)
    if effect and item.live then effect = effect .. ". Your values would stay on stage after the programmer is cleared" end
    return effect
end

-- What the first part of cue k has in one book and not in the other: the channels as a set.
local function addedTo(ctx, before, after, k)
    local had, out = Book.rows(ctx, before, k), {}
    for ui in pairs(Book.rows(ctx, after, k)) do if not had[ui] then out[ui] = true end end
    return out
end

-- Tells when a tracking break does not keep out everything.
--   later: the cues that look different afterwards, see Book.later.   Returns whether there is one
local function tellOpen(ctx, book, later)
    local different, open = {}, {}
    for _, cue in ipairs(later or {}) do different[cue] = true end
    for _, page in ipairs(book.pages) do
        if page.breaks and different[cueText(page.k)] then open[#open + 1] = cueText(page.k) end
    end
    if #open > 0 then
        ctx:warn("The tracking break in " .. (#open == 1 and "cue " or "cues ") .. table.concat(open, ", ")
            .. " does not keep out everything, see tracks_into. MA3 ignores it for what an overwrite takes out of a cue, for example, and when a cue is copied, as in an undo.")
    end
    return #open > 0
end

-- For a dry run: tells about the cues with a tracking break that the edit reaches.
--   before, after: the sequence, see Book.apply;  edited: number of the cue that the edit is about
--   later: see tellOpen
local function foreseeBreaks(ctx, before, after, edited, later)
    local reached, between = {}, {}
    for _, page in ipairs(after.pages) do
        if page.written and page.k ~= edited and page ~= Book.find(before, page.k) and next(addedTo(ctx, before, after, page.k)) ~= nil then
            table.insert(page.breaks and reached or between, cueText(page.k))
        end
    end
    local open = tellOpen(ctx, after, later)
    if #reached > 0 then
        ctx:warn("There is a tracking break in " .. (#reached == 1 and "cue " or "cues ") .. table.concat(reached, ", ")
            .. ", so MA3 would write the old values into it." .. (open and "" or " That way nothing changes from there on."))
    end
    if #between > 0 then
        ctx:warn("MA3 would also write old values into " .. (#between == 1 and "cue " or "cues ") .. table.concat(between, ", ")
            .. ", because there is a tracking break further behind and this cue has only the absolute or only the relative value of a channel.")
    end
    if after.notes.unclear then
        ctx:warn("The tracking break in cue " .. cueText(after.notes.unclear) .. " is a filter with rules that I cannot read, so I do not know what it stops. "
            .. "tracks_into is as if it stopped nothing.")
    end
end

-- With Cue Only the console takes care of the next cue. Tells what that does not cover.
--   different: channels that look different in a later cue
local function tellCueOnly(ctx, item, different)
    local gone, other = 0, 0
    for ui in pairs(different) do if item.removed[ui] then gone = gone + 1 else other = other + 1 end end
    if gone > 0 then
        ctx:warn("cue_only does not keep the values that a store takes out of a cue. " .. gone .. " of them are missing in the cues behind it as well, see tracks_into.")
    end
    if other > 0 then
        ctx:warn("cue_only only keeps the next cue as it was. Others look different, because of a tracking distance, see tracks_into.")
    end
end

local function tellHidden(ctx, n, by, where)
    if n == 0 then return end
    ctx:warn(n .. (n == 1 and " value" or " values") .. " in " .. where .. " cannot be seen on stage: part " .. by .. " of this cue has other values for the same attributes, and the highest part counts. "
        .. "Both are there because \"Allow Duplicates\" is on for this cue.")
end

-- For a dry run: which later cues would look different.
--   done: the edits of the same request that come first
local function foresee(ctx, seq, item, done)
    local before = Book.open(ctx, seq)
    for _, step in ipairs(done or {}) do before = Book.apply(ctx, before, step) end
    local after = Book.apply(ctx, before, item)
    local later, different = Book.later(ctx, before, after, item.k)
    if item.snap and item.snap.props.allow_duplicates then
        local n, by = hiddenOnes(item.expected, item.part, item.snap.parts)
        tellHidden(ctx, n, by, item.where)
    end
    foreseeBreaks(ctx, before, after, item.k, later)
    if item.cueOnly then tellCueOnly(ctx, item, different) end
    return later
end

-- What this edit left in a cue. Somebody else can change the cue in the same moment, right after
-- the store. That must not count as part of the edit: an undo would throw it away.
--   now, was:  snapshots of the cue
--   mine:      function(part number, channel, value): whether this edit can have changed it. value is
--              nil when it is gone
--   fields:    the properties that this edit left, see fieldsOf; nil when that is not known
-- Returns now without the work of others, and whether there was any.
local function withoutOthers(ctx, now, was, mine, fields)
    local before, parts, others = {}, {}, false
    for _, p in ipairs(was and was.parts or {}) do before[p.no] = p end
    for i, p in ipairs(now.parts) do
        local old, rows = before[p.no] and before[p.no].rows or {}, {}
        before[p.no] = nil
        for ui, v in pairs(p.rows) do
            if (old[ui] and Value.stored(old[ui], v)) or mine(p.no, ui, v) then rows[ui] = v else rows[ui], others = old[ui], true end
        end
        for ui, v in pairs(old) do
            if not p.rows[ui] and not mine(p.no, ui) then rows[ui], others = v, true end
        end
        parts[i] = { no = p.no, rows = rows, own = p.own, readable = p.readable, recipes = p.recipes, count = countKeys(rows) }
        ctx:work(p.count)
    end
    for _, p in pairs(before) do parts[#parts + 1], others = p, true end
    local left = {}
    for key, v in pairs(fields or {}) do
        local shown = fieldsOf(now.props)[key]
        if shown ~= nil and not sameField(v, shown) then left[key] = v end
    end
    if not others and next(left) == nil then return now, false end
    if others then table.sort(parts, function(a, b) return a.no < b.no end) else parts = now.parts end
    return {
        props = now.props, parts = parts, count = Cue.count(parts), readable = now.readable, left = next(left) and left or nil,
        print = { props = now.print.props, values = others and Cue.valuesPrint(ctx, parts) or now.print.values },
    }, true
end

local OTHERS = "Something else changed in %s at the same moment (%s), probably by somebody at the console. That is not part of this change. Read the cue again."

-- MA3 also writes into cues that nobody named, so that they go on looking as they did, see Book. What
-- ma3_undo_change needs to know about that is in the change log:
--   behind:     numbers of the cues with a tracking break that the change could reach
--   written:    what it wrote, a list of { cue, k, why, values, releases, rows }.   why: "cue_only", "break"
--               for a cue with a tracking break, or "between" for one in front of that, see Book.apply
--   taken_back: only for an undo: what it took out of such cues again, a list of { cue, k, why, values, rows,
--               backup, print }, with a copy of the cue from before that and its fingerprint afterwards
--   to_take_back: only for an undo that could not do all of that: what is still to do, like written
--   expected:   only until the change is done: the cues that it can write into, a list of { k, print }
-- rows is a text with a note about each value, see noteOf.

local MOST_NOTES = 4000 -- values per cue that are noted

local function hashOf(v) return string.format("%08x", Hash.crc32(Value.canon(v))) end

-- How a cue looked for one channel, in short. e: see Book.look, nil for nothing
local function lookNote(e) return e and hashOf(e.v) or "-" end

-- The note about one value: its channel ("12", "12r" for a relative one) and a checksum. The checksum
-- also tells when the patch changed since, and the channel is another one now.
local function noteOf(ctx, ui, v)
    local c = Channel.info(ctx, ui)
    return string.format("%d%s:%08x", c.ui, ui % 1 ~= 0 and "r" or "", Hash.crc32(tostring(c.fixture) .. " " .. c.attribute .. " " .. Value.canon(v)))
end

-- What is in the first part of a cue now and was not there before, as an entry of written, or nil. The
-- other way round it tells what was taken out.   was, now: snapshots
--   before: the sequence before, see Book. MA3 does not think of tracking distances for a tracking
--           break, so what it writes is not always what the cue looked like. The note then has a "~" with
--           the look
local function difference(ctx, k, was, now, before)
    local had, new, notes, n, releases = Cue.rowsOf(was, Cue.first(was)), {}, {}, 0, 0
    for ui, v in pairs(Cue.rowsOf(now, Cue.first(now))) do if not had[ui] then new[ui] = v end end
    if next(new) == nil then return nil end
    local look = before and Book.look(ctx, before, k, new) or {}
    for ui, v in pairs(new) do
        n, releases = n + 1, releases + (v.release and 1 or 0)
        if n <= MOST_NOTES then
            notes[n] = noteOf(ctx, ui, v)
            if before and not Book.same(look[ui] and look[ui].v, not v.release and v or nil) then notes[n] = notes[n] .. "~" .. lookNote(look[ui]) end
        end
        ctx:work(1)
    end
    return { cue = cueText(k), k = k, values = n, releases = releases > 0 and releases or nil, rows = n <= MOST_NOTES and table.concat(notes, " ") or nil }
end

-- A cue behind the edited one, as it is before the edit.   why: see written
local function behindCue(ctx, k, h, why) return { k = k, why = why, snap = Cue.snapshot(ctx, h) } end

-- The cues behind cue k that MA3 can write into because of a tracking break, added to a list.
--   channels: see Book.noticed
local function breaksBehind(ctx, seq, book, k, channels, out)
    out = out or {}
    for _, b in ipairs(Book.breaksBehind(ctx, book, k, channels)) do
        local h = Cue.find(seq, b)
        if h then out[#out + 1] = behindCue(ctx, b, h, Book.find(book, b).breaks and "break" or "between") end
    end
    return out
end

-- Reads these cues again after the edit: each of them gets "after", without what somebody else did there.
--   mine:   the channels that the edit changed, as a set. One half of a channel is enough, see Value
--   before: the sequence before the edit, see Book
local function readBehind(ctx, seq, behind, mine, before)
    for _, b in ipairs(behind) do
        local function ours(_, ui, v)
            local c = math.floor(ui)
            return (mine[c] ~= nil or mine[c + Value.RELATIVE] ~= nil) and (not v or Book.had(ctx, before, b.k, ui, v))
        end
        local h = Cue.find(seq, b.k)
        b.after = h and withoutOthers(ctx, Cue.snapshot(ctx, h), b.snap, ours, fieldsOf(b.snap.props)) or nil
    end
end

-- What MA3 wrote into these cues, for the change log.   before: see difference
local function writtenInto(ctx, behind, before)
    local out = {}
    for _, b in ipairs(behind) do
        local w = b.after and difference(ctx, b.k, b.snap, b.after, before)
        if w then w.why, out[#out + 1] = b.why, w end
    end
    return out
end

-- The numbers of all cues with a tracking break that an edit of cue k can reach, for the change log.
local function reachedFrom(book, k)
    local out = Json.array({})
    for _, page in ipairs(book.pages) do if page.k > k and page.breaks then out[#out + 1] = page.k end end
    return #out > 0 and out or nil
end

-- What MA3 wrote, for an answer.
local function tellWritten(ctx, written, out)
    for _, w in ipairs(written) do
        if w.why == "cue_only" then
            out.next_cue = { cue = w.cue, changed = true, k = w.k }
        else
            out.kept_by_break = out.kept_by_break or Json.array({})
            table.insert(out.kept_by_break, { cue = w.cue, k = w.k, values = w.values, releases = w.releases })
            ctx:warn(w.why == "break"
                and "Cue " .. w.cue .. " has a tracking break, so MA3 wrote " .. w.values .. " values into it that keep it as it was. ma3_undo_change takes them out again."
                or "MA3 also wrote " .. w.values .. " values into cue " .. w.cue .. ", because there is a tracking break further behind: what tracked into it before this change. ma3_undo_change takes them out again.")
        end
    end
end

-- Puts what was written into a change log entry that can have some already.
local function noteWritten(entry, written)
    if #written == 0 then return end
    entry.written = entry.written or Json.array({})
    for _, w in ipairs(written) do
        local old
        for _, e in ipairs(entry.written) do if e.k == w.k then old = e end end
        if old then
            old.values, old.releases = old.values + w.values, (old.releases or 0) + (w.releases or 0)
            old.rows = old.rows and w.rows and old.rows .. " " .. w.rows or nil
        else
            table.insert(entry.written, w)
        end
    end
end

-- The properties that an edit left in a cue: see withoutOthers.
local function fieldsAfter(record)
    local out = fieldsOf(record.props)
    for key, v in pairs(record.left or {}) do out[key] = v end
    return out
end

-- Stops when a value that is about to be stored is not in the programmer any more. Somebody else has
-- set the same channel then.
local function stillThere(ctx, item)
    local n, example = 0, nil
    for ui, e in pairs(item.expected) do
        if not e.optional then
            local rows = {}
            Prog.read(rows, math.floor(ui))
            local v = rows[ui]
            if not Value.identical(e.value, v) or (item.live and Prog.owner(ctx, ui, v) == "not ours") then n, example = n + 1, example or ui end
        end
    end
    if n == 0 then return end
    local c = Channel.info(ctx, example)
    fail("lost", "Somebody else set " .. (n == 1 and "a value" or n .. " values") .. " on the same channels just now, for example " .. c.attribute .. " of fixture "
        .. tostring(c.fixture) .. ". " .. ONLY_ONE .. ", so nothing was stored. Try again when they are done.", { retry_safe = true })
end

-- Stores what is in the programmer to one cue or part, checks the result and writes the change
-- log. Used for the live programmer and inside Preview.
local function commit(ctx, seq, item, allowLive)
    local k, part, snap = item.k, item.part, item.snap
    local where = item.where .. " in sequence " .. seq.no
    local partExists = false
    for _, p in ipairs(snap and snap.parts or {}) do if p.no == part then partExists = true end end
    local mode = partExists and (item.mode or "merge") or nil
    local action = not snap and "create" or mode or "new part"

    local watched, before = { { k = k, snap = snap } }, Book.open(ctx, seq)
    if snap then before = Book.with(before, k, pageOf(k, snap)) end
    local follower = item.cueOnly and Seq.following(seq, k)
    item.behind = {}
    if follower then item.behind[1] = behindCue(ctx, follower.k, follower.h, "cue_only") end
    if item.cueOnly then watched.next = follower and follower.k or false end
    -- With Cue Only something new can start in the cue behind it.
    breaksBehind(ctx, seq, before, follower and follower.k or k, union(item.expected, Book.noticed(ctx, before, item.edit(before), k)), item.behind)
    for _, b in ipairs(item.behind) do
        watched[#watched + 1] = b
        before = Book.with(before, b.k, pageOf(b.k, b.snap))
    end
    local twice = item.again and item.hidden(before)
    -- Time has passed since the cue was read.
    local was = Stage.ready(ctx, seq, watched, function(quick) return storeEffect(ctx, seq, item, { quick = quick }) end, allowLive, function()
        if item.live then needNormal() end -- somebody can switch this station to Preview at any time
        stillThere(ctx, item)
    end)

    local entry, target = item.entry, nil
    local earlier = entry and entry.summary
    if entry then
        -- Undoing any part of a new cue means to delete it, so all of them are one change.
        target = entry.targets[1]
        entry.summary = earlier .. ", and " .. item.what .. " in " .. item.where
    else
        target = { k = k, part = part, action = action, before = Cue.record(snap), backup = item.backup, read = item.known or nil }
        entry = { kind = "cue", summary = "Stored " .. item.what .. " in sequence " .. seq.no .. " " .. item.where, sequence = seq.no,
            new_sequence = seq.h == nil or nil, targets = Json.array({ target }) }
    end
    entry.behind = entry.behind or reachedFrom(before, k)
    Log.begin(ctx, entry, item.behind)
    local stored, verified, report, fields = false, nil, nil, nil
    local ok, err = pcall(function()
        -- Name the part when the cue has several; otherwise leave it to the console.
        local partNo = (part > 0 or (snap and #snap.parts > 1)) and part or nil
        Edit.store(ctx, seq, k, partNo, mode, item.cueOnly)
        stored = true
        ctx:pause()
        if twice then
            item.again()
            ctx:hold(function()
                stillThere(ctx, item)
                Edit.store(ctx, seq, k, partNo, "merge", false)
            end)
            ctx:pause()
        end
        if not seq.h then seq.h = Seq.find(ctx, seq.no) end
        verified, report = Edit.verify(ctx, seq, k, part, item.expected, Cue.rowsOf(snap, part), mode)
        local code, message = Edit.problem(report, where, countKeys(item.expected))
        if code then fail(code, message) end
        if snap and not snap.props.allow_duplicates then
            local n, by = hiddenOnes(item.expected, part, verified.parts)
            if n > 0 then
                -- Sometimes what it takes out of another part leaves garbage there. Nobody can foresee that.
                fail("stored_wrong", "MA3 said OK, but it left " .. n .. " wrong values for the same attributes in part " .. by .. " of the cue. They win over what was stored in "
                    .. where .. ". Storing to part " .. by .. " instead avoids that.")
            end
        end
        -- A store changes no properties. What a new cue or part starts with is up to the console.
        fields = snap and fieldsOf(snap.props) or { trigger_type = "Go", trigger_time = 0 }
        for key, v in pairs(fieldsOf(verified.props)) do if fields[key] == nil then fields[key] = v end end
        if item.name then fields[part .. " name"] = Cue.given(Edit.name(ctx, seq, k, part, item.name)) end
        for name, v in pairs(item.timing or {}) do fields[part .. " " .. name] = v end
        if item.timing then Edit.timing(ctx, seq, k, part, item.timing) end
        if item.trigger then
            local trigger = Edit.triggerAfter(seq, k, item.trigger)
            Edit.trigger(ctx, seq, k, item.trigger)
            fields.trigger_type, fields.trigger_time = trigger.type, trigger.time
        end
    end)

    -- What is there now, for the log and for the next change check. From here on nothing is changed
    -- any more, so a stop would only take the answer away.
    local wasCleaning, final, others, written = ctx.cleaning, nil, false, {}
    ctx.cleaning = true
    local okRead, problem = pcall(function()
        local h = seq.h and Cue.find(seq, k)
        local raw = h and Cue.snapshot(ctx, h) or nil
        final = raw
        if raw and verified then
            local first = { props = raw.props, parts = verified.parts, count = verified.count, readable = verified.readable,
                print = { props = raw.print.props, values = verified.print.values } }
            local holds = Cue.rowsOf(verified, part)
            final, others = withoutOthers(ctx, first, snap, function(no, ui)
                -- MA3 takes what is in this part out of the other ones, sometimes both halves of a channel.
                if no ~= part then return holds[ui] ~= nil or holds[Value.otherHalf(ui)] ~= nil end
                return not report.foreign[ui]
            end, ok and fields or nil)
            others = others or raw.print.values ~= verified.print.values
        end
        if others then
            local what = namesOf(final.left or {})
            if final.print.values ~= raw.print.values then table.insert(what, 1, "values") end
            ctx:warn(OTHERS:format(where, table.concat(what, ", ")))
        end
        target.after, target.gone = Cue.record(final), not final or nil
        readBehind(ctx, seq, item.behind, union(union(item.expected, item.removed), report and report.foreign or {}), before)
        written = writtenInto(ctx, item.behind, before)
        noteWritten(entry, written)
    end)
    if not okRead then ctx:warn("The cue could not be read completely after the store (" .. (type(problem) == "table" and problem.message or tostring(problem)) .. "). Read it again.") end
    -- When a later part of a new cue was not stored, what was stored before stays a change.
    if earlier and not stored then entry.summary = earlier end
    Log.finish(ctx, entry, (ok or (earlier and not stored)) and "done" or "failed")
    item.after, item.entry = final, entry
    if not ok then
        if type(err) ~= "table" then err = { code = "plugin_error", message = "The plugin ran into an error: " .. tostring(err) } end
        if stored then
            err.change_id = entry.id
            err.message = err.message .. " Look at the cue, or put the old state back with ma3_undo_change(\"" .. entry.id .. "\""
                .. (others and ", override=True" or "") .. ")."
        end
        error(err, 0)
    end

    local name
    for _, p in ipairs(final and final.props.parts or {}) do if p.part == part then name = p.name end end
    local out = {
        cue = cueText(k), k = k, part = part > 0 and part or nil, name = name,
        action = ({ create = "created", merge = "merged", overwrite = "overwritten", ["new part"] = "part added" })[action],
        values = report.stored, change_id = entry.id, new_sequence = entry.new_sequence, backup = backupInfo(target.backup),
        not_stored = report.skipped > 0 and report.skipped or nil,
        -- Without a fingerprint the client has to read the cue before it can change it again.
        print = item.known and final and { props = not final.left and final.print.props or nil, values = final.print.values } or nil,
    }
    tellWritten(ctx, written, out)
    if report.unlinked > 0 then
        ctx:warn(report.unlinked .. " values in " .. where .. " are stored without the link to their preset, so they will not follow when the preset is changed.")
    end
    local taken = 0
    for _, p in ipairs(snap and snap.parts or {}) do
        local rows = p.no ~= part and Cue.rowsOf(final, p.no) or p.rows
        for ui in pairs(p.rows) do if not rows[ui] then taken = taken + 1 end end
    end
    if taken > 0 then
        ctx:warn("MA3 took " .. taken .. " values out of other parts of cue " .. cueText(k)
            .. ". Unless \"Allow Duplicates\" is on, a cue holds each attribute of a fixture only once, in the part it was stored to last.")
    end
    if mode == "merge" and next(item.removed) ~= nil then
        ctx:warn("MA3 took " .. countKeys(item.removed) .. " values out of " .. item.where .. " (" .. table.concat(attributesOf(ctx, item.removed, {}), ", ")
            .. "), because the new ones are another way to say the same thing. A fixture has either pan and tilt or XYZ, for example, and either RGB or HSB.")
    end
    if snap and snap.props.allow_duplicates then
        local n, by = hiddenOnes(item.expected, part, final and final.parts or {})
        tellHidden(ctx, n, by, item.where)
    end
    local after, different = Book.with(before, k, pageOf(k, final)), nil
    for _, b in ipairs(item.behind) do after = Book.with(after, b.k, pageOf(b.k, b.after)) end
    out.tracks_into, different = Book.later(ctx, before, after, k)
    tellOpen(ctx, after, out.tracks_into)
    if follower then
        local changed = false
        for _, w in ipairs(written) do changed = changed or w.k == follower.k end
        out.next_cue = { cue = cueText(follower.k), changed = changed, k = changed and follower.k or nil } -- with k the client forgets it
        tellCueOnly(ctx, item, different)
    end
    if not report.readable then
        ctx:warn("The console did not hand out the stored values of " .. where .. ", so they could not be checked. Look at the cue at the console.")
    elseif report.unsure > 0 then
        ctx:warn(report.unsure .. " values in " .. where .. " are not the ones that were visible in the programmer. Those probably belong to another user. Read the cue and compare.")
    end
    Stage.moved(ctx, seq, was, before, after, k, (item.trigger or not snap) and k or nil)
    ctx.cleaning = wasCleaning
    return out
end

-- Stores the live programmer (select, set, store).
operation("cue.store", "program", "storing", function(ctx, a)
    Preview.needClean()
    Prog.lease(ctx)
    local seq = Seq.resolve(ctx, a.sequence, true)
    local item = { k = cueNumber(a.cue), part = integer(a.part, "The part", 0, 255, 0), mode = checkMode(a.mode),
        cueOnly = a.cue_only == true, name = cleanName(a.name), timing = a.timing or {}, live = true, what = "the live programmer" }
    local k = item.k
    item.where = "cue " .. cueText(k) .. (item.part > 0 and " part " .. item.part or "")
    Edit.checkTiming(item.timing)
    checkEditable(seq, k)
    Edit.checkStorePreferences()

    local scan = Prog.scan(ctx)
    local lost = lostOnes(ctx, scan.rows)
    if lost and not a.override then fail("lost", "Nothing was stored. " .. lost .. " Ask the operator; override=True stores the rest.") end
    if scan.active == 0 then
        fail("programmer_empty", scan.count > 0
            and "Nothing was stored: the " .. scan.count .. " values in the programmer are not active any more, because they were stored already. MA3 would write an empty cue. Set the values again."
            or "Nothing was stored: the programmer is empty, so MA3 would write an empty cue.")
    end
    -- The console shows the values of all users, but only stores those of this one.
    local expected, foreign, stored, removes, users = {}, 0, 0, 0, {}
    for ui, v in pairs(scan.rows) do
        local owner, user = Prog.owner(ctx, ui, v)
        if owner == "not ours" then
            if v.active then foreign, users[user] = foreign + 1, true end
        elseif not v.active then
            stored = stored + 1
        else
            expected[ui] = { value = v, optional = owner ~= "ours" }
            if v.remove then removes = removes + 1 end
        end
    end
    users = table.concat(sortedKeys(users), ", ")
    if next(expected) == nil then
        fail("programmer_empty", "Nothing was stored: " .. (stored > 0 and "your " .. stored .. " values were stored already and are not active any more, and " or "")
            .. "the " .. (foreign == 1 and "value that is visible belongs" or foreign .. " values that are visible belong") .. " to " .. users .. ". Set your values again.")
    elseif removes > 0 then
        fail("not_supported", "Nothing was stored: " .. removes .. " values in the programmer would take something out of the cue (At Remove). I cannot check that. Store them at the console.")
    end
    if next(Channel.displaced(ctx, expected, expected)) ~= nil then
        fail("conflict", "Nothing was stored: the programmer holds two ways to say the same thing for a fixture, for example Pan and XYZ, or RGB and HSB. "
            .. "MA3 would keep only one of them. Clear the programmer and set the values again, only one kind.")
    end

    local h = Cue.find(seq, k)
    item.snap = h and Cue.snapshot(ctx, h) or nil
    setExpected(ctx, item, expected)
    local problem, known = Cue.guard(seq, k, item.snap, a.seen, a.override, "values", a.dry_run)
    item.known = known
    local effect = storeEffect(ctx, seq, item)
    local hidden = item.hidden(Book.open(ctx, seq))
    hidden = hidden and "Nothing was stored: part " .. hidden .. " of cue " .. cueText(k) .. " has other values for some of these channels. MA3 would not take all of them out of it, "
        .. "and there they win over what is stored in " .. item.where .. ". Store to part " .. hidden .. " instead, or use ma3_set_cue_values or ma3_apply_preset_to_cue, which take care of that."
    local out = sequenceHead(seq)
    if a.dry_run then
        out.dry_run, out.cue, out.exists, out.values, out.removes = true, cueText(k), item.snap ~= nil, countKeys(expected), countKeys(item.removed)
        out.would_stop, out.live_effect = problem and problem.message or hidden, effect
        out.tracks_into = foresee(ctx, seq, item)
        return out
    end
    if hidden then fail("conflict", hidden) end
    Stage.permit(ctx, effect, a.allow_live)

    ctx:openUndo("MCP: store cue " .. cueText(k))
    if a.backup ~= false then item.backup = Backup.copy(ctx, seq, k, item.snap) end
    local r = commit(ctx, seq, item, a.allow_live)
    for ui, mine in pairs(G.ours or {}) do if expected[ui] then mine.stored = true end end
    for key, v in pairs(r) do out[key] = v end
    if lost then ctx:warn(lost) end
    if r.not_stored then
        ctx:warn(r.not_stored .. " values that were visible are not in the cue. They probably belong to another user.")
    end
    noteNext(ctx, seq, k)
    ctx:warn("The values are still in the live programmer. Clear it now with ma3_clear_programmer.")
    return out
end)


-- ---- programming in Preview -------------------------------------------------

-- Checks one cue of the request. Nothing is changed here.
--   planned: the triggers of the cues that come before it in the request, see Seq.goesOn. Its own
--            trigger is added.
local function checkItem(ctx, seq, it, a, planned)
    local item = {
        k = cueNumber(it.cue), part = integer(it.part, "The part", 0, 255, 0), mode = checkMode(it.mode),
        cueOnly = it.cue_only == true, name = cleanName(it.name), timing = it.timing or {}, trigger = it.trigger, looks = {},
    }
    item.where = "cue " .. cueText(item.k) .. (item.part > 0 and " part " .. item.part or "")
    Edit.checkTiming(item.timing)
    if type(it.looks) ~= "table" or #it.looks == 0 then fail("bad_argument", item.where .. " has no content.") end
    local what = {}
    for _, l in ipairs(it.looks) do
        local look = { text = tostring(l.fixtures or ""), terms = Selection.parse(l.fixtures), presets = {}, values = {} }
        Selection.verify(look.terms)
        for _, p in ipairs(l.presets or {}) do
            local preset = Preset.resolve(p)
            table.insert(look.presets, preset)
            what[#what + 1] = "preset " .. preset.ref .. " on " .. look.text
        end
        for _, pair in ipairs(l.values or {}) do
            attributeIndex(pair[1])
            table.insert(look.values, { name = pair[1], value = percent(pair[2], tostring(pair[1])) })
            what[#what + 1] = pair[1] .. " " .. plain(pair[2]) .. " on " .. look.text
        end
        if #look.presets + #look.values == 0 then fail("bad_argument", item.where .. " needs a preset or values.") end
        table.insert(item.looks, look)
    end
    item.what = table.concat(what, ", ")

    checkEditable(seq, item.k)
    local h = Cue.find(seq, item.k)
    item.snap = h and Cue.snapshot(ctx, h) or nil
    item.problem, item.known = Cue.guard(seq, item.k, item.snap, it.seen, it.override or a.override, "values", a.dry_run)
    item.planned = {}
    for k, trigger in pairs(planned) do item.planned[k] = trigger end
    -- The running cue itself, and the one that plays next. What tracks into the running cue is
    -- checked when the values are known.
    if not a.dry_run and not a.allow_live then
        Stage.stopIfLive(storeEffect(ctx, seq, item, { planned = item.planned, quick = true }))
    end
    if item.trigger or not (h or planned[item.k]) then planned[item.k] = Edit.triggerAfter(seq, item.k, item.trigger) end
    return item
end

-- Whether the programmer still holds this value just as it was set. now can be nil.
local function kept(v, now) return Value.identical(v, now) and Value.looksSame(v, now) end

-- Takes out of the Preview programmer what a command activated without being asked for, and puts back
-- what it changed: one for Pan also activates Tilt, and one for red makes green and blue lose the
-- link to their preset.
--   reach:  the channels that the command can have set, as a set;  before: their values until then
--   want:   what the programmer should hold: { [channel] = { value, preset } }
local function tidy(ctx, reach, before, want)
    local extra, lost = {}, {}
    for ui, v in pairs(rowsOn(ctx, reach)) do
        if not want[ui] and v.active and not Value.identical(v, before[ui]) then extra[ui] = true end
    end
    if next(extra) ~= nil then Prog.takeOff(ctx, extra) end
    local rows = rowsOn(ctx, reach)
    for ui, w in pairs(want) do
        if w.preset and reach[math.floor(ui)] and not kept(w.value, rows[ui]) then
            lost[w.preset] = lost[w.preset] or {}
            lost[w.preset][ui] = true
        end
    end
    for _, ref in ipairs(sortedKeys(lost)) do
        Prog.each(ctx, lost[ref], function(names) ctx:cmd("Attribute " .. names .. " At Preset " .. ref) end)
    end
end

-- Puts one look into the Preview programmer and adds to build what the cue has to hold:
--   build.want:      { [channel] = { value, preset } }, with the number of the preset that it came with
--   build.untouched: channels that MA3 would have set together with these, as a set
--   build.empty:     fixtures without any value
local function applyLook(ctx, pv, look, build)
    local list, want = Selection.apply(ctx, look.terms), build.want
    if #list == 0 then fail("not_found", "\"" .. look.text .. "\" selects no fixtures.") end
    local reach = channelsOn(ctx, Fixture.reach(ctx, setOf(list)))
    local function add(mine, preset)
        -- What these take out of the programmer is not wanted any more, for example a pan from before when
        -- there is an XYZ now. The later one wins.
        for ui in pairs(Channel.displaced(ctx, want, mine)) do want[ui] = nil end
        for ui, v in pairs(mine) do want[ui] = { value = v, preset = preset } end
        pv.put(mine)
    end

    for _, p in ipairs(look.presets) do
        local mine = {}
        ctx:hold(function() -- so whatever changes comes from this preset
            local before = rowsOn(ctx, reach)
            pv.free(reach, before)
            ctx:cmd("At Preset " .. p.ref)
            local rows = rowsOn(ctx, reach)
            for ui, v in pairs(rows) do
                if Value.presets(v)[p.addr] or not Value.identical(v, before[ui]) then mine[ui] = v end
            end
        end)
        if next(mine) == nil then
            fail("nothing_applied", "Preset " .. p.ref .. " (" .. tostring(p.name) .. ") has no values for " .. look.text .. ".")
        end
        add(mine, p.ref)
    end

    if #look.values > 0 then
        local targets, mine = targetsOf(ctx, list, look.values, look.text), {}
        local related = relatedTo(ctx, targets, reach)
        ctx:hold(function()
            local before = rowsOn(ctx, reach)
            pv.free(reach, before)
            for _, w in ipairs(look.values) do setAttribute(ctx, w.name, w.value) end
            local rows = rowsOn(ctx, reach)
            for _, w in ipairs(look.values) do
                for ui in pairs(w.channels) do
                    local v = rows[ui]
                    local level = v and v.active and v.steps[1] and v.steps[1].level
                    if not level or not Value.near(level, w.value) then
                        fail("not_applied", "MA3 set " .. w.name .. " of fixture " .. tostring(Channel.info(ctx, ui).fixture) .. " to "
                            .. (level and plain(level) or "nothing") .. " instead of " .. plain(w.value) .. ".")
                    elseif #v.steps > 1 then
                        -- MA3 puts a value into the first step of a phaser that is there already.
                        fail("not_applied", w.name .. " of fixture " .. tostring(Channel.info(ctx, ui).fixture) .. " would not be a fixed value but a phaser with "
                            .. #v.steps .. " steps, because a phaser is running on it or came with a preset. Use a preset for " .. w.name .. " instead.")
                    end
                    mine[ui] = v
                end
            end
            add(mine)
            tidy(ctx, reach, before, want)
        end)
        for ui in pairs(related) do build.untouched[ui] = true end
    end

    for _, sf in ipairs(list) do
        local any = false
        for ui in pairs(channelsOn(ctx, Fixture.reach(ctx, { [sf] = true }))) do any = any or want[ui] ~= nil or want[ui + Value.RELATIVE] ~= nil end
        if not any then table.insert(build.empty, Fixture.label(Fixture.info(ctx, sf))) end
    end
end

-- Everything that the store has to put into the cue. Stops when the programmer does not hold it.
local function expectedRows(ctx, build)
    local channels, expected, wrong, example = {}, {}, 0, nil
    for ui in pairs(build.want) do channels[math.floor(ui)] = true end
    local rows = rowsOn(ctx, channels)
    for ui, w in pairs(build.want) do
        if not kept(w.value, rows[ui]) then wrong, example = wrong + 1, example or Channel.info(ctx, ui) end
        expected[ui] = { value = w.value }
    end
    if wrong > 0 then
        fail("not_applied", "MA3 did not keep " .. (wrong == 1 and "a value" or wrong .. " values") .. " while the others were set, for example " .. example.attribute
            .. " of fixture " .. tostring(example.fixture) .. ". Some attributes only work together or not at all. Nothing was stored. "
            .. "Try it with fewer presets and values for these fixtures.")
    end
    return expected
end

local function valuesOf(expected)
    local rows = {}
    for ui, e in pairs(expected) do rows[ui] = e.value end
    return rows
end

-- Builds one cue in the Preview programmer and stores it. Returns what goes into the answer.
--   done: in a dry run, the edits of the same request that come before this one
local function programItem(ctx, pv, seq, item, a, done)
    local build
    local function put()
        build = { want = {}, untouched = {}, empty = Json.array({}) }
        for _, look in ipairs(item.looks) do applyLook(ctx, pv, look, build) end
        return expectedRows(ctx, build)
    end
    function item.again()
        pv.clear()
        put()
    end
    setExpected(ctx, item, put())

    local r
    if a.dry_run then
        r = {
            cue = cueText(item.k), part = item.part > 0 and item.part or nil, action = "would " .. (item.snap and (item.mode or "merge") or "create"),
            values = countKeys(item.expected), removes = next(item.removed) and countKeys(item.removed) or nil, rows = rowsOut(ctx, valuesOf(item.expected)),
            would_stop = item.problem and item.problem.message or nil,
            live_effect = storeEffect(ctx, seq, item, { planned = item.planned, done = done }),
            tracks_into = foresee(ctx, seq, item, done),
        }
        done[#done + 1] = item
    else
        r = commit(ctx, seq, item, a.allow_live)
    end
    if #build.empty > 0 then r.fixtures_without_values = build.empty end
    r.untouched = attributesOf(ctx, build.untouched, build.want)
    return r
end

-- Do values in Preview stay off the stage? Only for the check on a real console
-- (ma3_mcp/test_endpoints.py): everything that edits cues relies on it, and the output before and
-- after an edit does not tell what happened in between. Stores nothing.
operation("preview.probe", "program", "the test of Preview", function(ctx, a)
    local look = { text = tostring(a.fixtures or ""), terms = Selection.parse(a.fixtures), presets = {},
        values = { { name = "Dimmer", value = percent(a.level, "The level") } } }
    Selection.verify(look.terms)
    ctx.summary = "Tested whether values in Preview stay off the stage"
    local before = outputNow(ctx, a.universes)
    -- Adds what is not as before to a set.
    local function watch(set, seconds)
        for _ = 1, math.ceil(seconds / 0.1) do
            ctx:pause(0.1)
            local now = outputNow(ctx, a.universes)
            for key in pairs(union(before, now)) do
                local x, y = before[key], now[key]
                local levels = type(x or y) == "number"
                if levels and math.abs((x or 0) - (y or 0)) > 0.5 or not levels and x ~= y then set[key] = true end
            end
        end
    end
    -- What moves by itself, for example in an effect, says nothing.
    local moving, inside, after, build = {}, {}, {}, { want = {}, untouched = {}, empty = {} }
    watch(moving, 1)
    Preview.run(ctx, "testing Preview", function(pv)
        applyLook(ctx, pv, look, build)
        expectedRows(ctx, build)
        watch(inside, integer(a.seconds, "The time", 1, 10, 1))
        expectedRows(ctx, build)
    end)
    watch(after, 0.5)
    local function changed(set)
        for key in pairs(moving) do set[key] = nil end
        return Json.array(sortedKeys(set))
    end
    return { values = countKeys(build.want), moving = countKeys(moving), changed_inside = changed(inside), changed_after = changed(after) }
end)

-- Cuts the request into runs of Preview. Backups are made outside, before a run starts. So a cue that
-- something before it in the request changes already, also by Cue Only or a tracking break, has to wait
-- for the next run. Only a part that joins the one before it needs no backup: undoing them deletes the cue.
local function inRuns(seq, items)
    local there, last = {}, 0 -- the cues that exist by then, and the last one with a tracking break
    for _, c in ipairs(Seq.cues(seq)) do
        there[c.k] = true
        if Cue.flag(c.h, "Break") then last = c.k end
    end
    local runs, run, changed = {}, nil, nil
    local new = nil -- number of the cue that the item before this one belongs to, if it was created here
    for _, item in ipairs(items) do
        item.joins = new == item.k
        if not run or (changed[item.k] and not item.joins) then
            run, changed = {}, {}
            runs[#runs + 1] = run
        end
        run[#run + 1] = item
        if not item.joins then new = not there[item.k] and item.k or nil end
        changed[item.k], there[item.k] = true, true
        local behind
        for k in pairs(there) do
            if k > item.k and item.cueOnly and (not behind or k < behind) then behind = k end
            if k > item.k and k <= last then changed[k] = true end
        end
        if behind then changed[behind] = true end
    end
    return runs
end

-- Builds cues in Preview: nothing changes on stage and the live programmer stays as it is.
operation("cue.program", "program", "the edit", function(ctx, a)
    local seq = Seq.resolve(ctx, a.sequence, true)
    if type(a.items) ~= "table" or #a.items == 0 then fail("bad_argument", "No cues were given.") end
    Edit.checkStorePreferences()
    Preview.needClean()

    -- Check everything before anything is changed.
    local items, listed, planned = {}, {}, {}
    for i, it in ipairs(a.items) do
        ctx.step = "checking cue " .. i .. " of " .. #a.items
        local item = checkItem(ctx, seq, it, a, planned)
        if listed[item.where] then fail("bad_argument", item.where .. " is in the list twice. Put everything for it into one entry.") end
        listed[item.where] = true
        item.place = i
        items[i] = item
    end

    ctx:openUndo("MCP: program sequence " .. seq.no)
    local results, same = Json.array({}), true
    local known = {} -- cues as this request left them
    local latest     -- the change log entry of the item before
    local done = {}  -- in a dry run: what the earlier ones do, see Stage
    local function answer()
        local out = sequenceHead(seq)
        out.cues, out.dry_run = results, a.dry_run or nil
        return out
    end

    local function one(pv, item)
        ctx.step = item.where .. " (" .. item.place .. " of " .. #items .. ")"
        if known[item.k] then item.snap, item.known = known[item.k], known[item.k].known end
        item.entry = item.joins and latest or nil
        local ok, r = pcall(programItem, ctx, pv, seq, item, a, done)
        if ok then
            results[#results + 1] = r
            if a.dry_run then return end
            latest = item.entry
            known[item.k] = item.after
            if item.after then item.after.known = item.known end
            for _, b in ipairs(item.behind) do
                known[b.k] = b.after
                -- The client only knows this cue when it has read it.
                for _, other in ipairs(items) do if b.after and other.k == b.k then b.after.known = other.known end end
            end
            return
        end
        if type(r) ~= "table" then r = { code = "plugin_error", message = "The plugin ran into an error: " .. tostring(r) } end
        if #items > 1 then
            r.message = "Stopped at " .. item.where .. " (" .. item.place .. " of " .. #items .. "): " .. r.message
            if #results > 0 and not a.dry_run then
                r.message = r.message .. " The " .. #results .. " before it were stored."
                r.result = answer()
            end
        end
        error(r, 0)
    end

    for _, run in ipairs(a.dry_run and { items } or inRuns(seq, items)) do
        local ok, err = pcall(function()
            if not a.dry_run and a.backup ~= false then
                ctx.step = "making backups"
                for _, item in ipairs(run) do
                    item.snap = known[item.k] or item.snap
                    if not item.joins then item.backup = Backup.copy(ctx, seq, item.k, item.snap) end
                end
            end
            local what = "programming " .. (#items == 1 and items[1].where or #items .. " cues") .. " in sequence " .. seq.no
            local _, unchanged = Preview.run(ctx, what, function(pv)
                for i, item in ipairs(run) do
                    if i > 1 then pv.clear() end
                    one(pv, item)
                end
                return answer()
            end, function()
                if a.dry_run then return "Nothing was stored." end
                if #results == #items then return "The edit itself was made." end
                return #results .. " of " .. #items .. " cues were stored."
            end)
            same = same and unchanged
        end)
        if not ok then
            -- Also when it stopped between two cues.
            if type(err) ~= "table" then err = { code = "plugin_error", message = "The plugin ran into an error: " .. tostring(err) } end
            if #results > 0 and not a.dry_run and not err.result then
                err.message = err.message .. " " .. #results .. " of " .. #items .. " cues were stored before that."
                err.result = answer()
            end
            error(err, 0)
        end
    end
    local out = answer()
    out.live_programmer = same and "unchanged" or "different from before: either another user changed theirs meanwhile, or look at yours"
    if not a.dry_run then
        for _, item in ipairs(items) do noteNext(ctx, seq, item.k) end
    end
    return out
end)


-- ---- name, timing, trigger, delete ------------------------------------------

operation("cue.props", "program", "the edit", function(ctx, a)
    Preview.needClean()
    local seq, k = Seq.resolve(ctx, a.sequence), cueNumber(a.cue)
    local part = integer(a.part, "The part", 0, 255, 0)
    local h = Cue.need(seq, k)
    local timing, name = a.timing or {}, cleanName(a.name)
    Edit.checkTiming(timing)
    local kind = a.trigger and Edit.checkTrigger(a.trigger)
    if not Cue.part(h, part) then fail("not_found", Cue.address(seq, k) .. " has no part " .. part .. ".") end
    if next(timing) == nil and not kind and not name then fail("bad_argument", "There is nothing to change: no time, name or trigger was given.") end
    checkEditable(seq, k)
    local snap = Cue.snapshot(ctx, h)
    local problem, known = Cue.guard(seq, k, snap, a.seen, a.override, "props", a.dry_run)
    local trigger, touches = kind and Edit.triggerAfter(seq, k, a.trigger) or nil, next(timing) ~= nil
    local function effect(quick)
        return Stage.effect(ctx, seq, { { k = k, touches = touches, trigger = trigger } }, { quick = quick })
    end

    local what = Json.array({})
    if name then what[#what + 1] = "name \"" .. name .. "\"" end
    for _, pair in ipairs(Cue.TIMES) do
        if timing[pair[1]] then what[#what + 1] = pair[1] .. " " .. plain(timing[pair[1]]) end
    end
    if kind then what[#what + 1] = "trigger " .. kind .. (a.trigger.time and " " .. plain(a.trigger.time) or "") end
    local out = sequenceHead(seq)
    out.cue, out.part, out.set = cueText(k), part, what
    if a.dry_run then
        out.dry_run, out.name, out.would_stop, out.live_effect = true, snap.props.name, problem and problem.message or nil, effect()
        return out
    end

    ctx:openUndo("MCP: edit cue " .. cueText(k))
    local was = Stage.ready(ctx, seq, { { k = k, snap = snap, what = "props" } }, effect, a.allow_live)
    local target = { k = k, part = part, action = "properties", before = Cue.record(snap), read = known or nil }
    local entry = Log.begin(ctx, { kind = "cue", sequence = seq.no, targets = Json.array({ target }),
        summary = "Set " .. table.concat(what, ", ") .. " in sequence " .. seq.no .. " cue " .. cueText(k) .. (part > 0 and " part " .. part or "") })
    local fields = fieldsOf(snap.props)
    local ok, err = pcall(function()
        if name then fields[part .. " name"] = Cue.given(Edit.name(ctx, seq, k, part, name)) end
        for field, v in pairs(timing) do fields[part .. " " .. field] = v end
        Edit.timing(ctx, seq, k, part, timing)
        if kind then
            fields.trigger_type, fields.trigger_time = trigger.type, trigger.time
            Edit.trigger(ctx, seq, k, a.trigger)
        end
    end)
    ctx.cleaning = true -- only the log and the answer are missing
    local now, others = Cue.find(seq, k), false
    local final = now and Cue.snapshot(ctx, now) or nil
    if final and ok then final, others = withoutOthers(ctx, final, final, function() return true end, fields) end
    target.after, target.gone = Cue.record(final), not final or nil
    Log.close(ctx, entry, ok, err)
    if not final then fail("changed", "Cue " .. cueText(k) .. " was deleted by someone else while I was changing it.") end
    if others then ctx:warn(OTHERS:format("cue " .. cueText(k), table.concat(namesOf(final.left), ", "))) end
    Stage.moved(ctx, seq, was, nil, nil, touches and k or nil, kind and k or nil)
    out.k, out.change_id = k, entry.id
    out.name, out.trigger_type, out.trigger_time = final.props.name, final.props.trigger_type, final.props.trigger_time
    out.print = known and { props = others and "?" or final.print.props } or nil -- the client has not seen the values
    for _, p in ipairs(final.props.parts) do
        if p.part == part then for _, pair in ipairs(Cue.TIMES) do out[pair[1]] = p[pair[1]] end end
    end
    return out
end)

local function deleteCue(ctx, seq, k)
    ctx:cmd("Delete " .. Cue.address(seq, k) .. " /NoConfirmation", true)
    if not ctx:waitFor(0.5, function() return Cue.find(seq, k) == nil end) then
        fail("not_applied", "MA3 said OK, but cue " .. cueText(k) .. " is still there.")
    end
end

local function withoutCue(k)
    return { k = k, touches = true, trigger = false, edit = function(book) return Book.with(book, k, nil) end }
end

operation("cue.delete", "program", "deleting", function(ctx, a)
    Preview.needClean()
    local seq, k = Seq.resolve(ctx, a.sequence), cueNumber(a.cue)
    checkEditable(seq, k)
    local snap = Cue.snapshot(ctx, Cue.need(seq, k))
    local problem, known = Cue.guard(seq, k, snap, a.seen, a.override, "values", a.dry_run)
    local steps = { withoutCue(k) }
    local book = Book.with(Book.open(ctx, seq), k, pageOf(k, snap))
    local function effect(quick) return Stage.effect(ctx, seq, steps, { quick = quick }) end
    local after, out = Book.apply(ctx, book, steps[1]), sequenceHead(seq)
    local held = Stage.holds(ctx, seq, k)
    out.cue, out.name, out.values, out.tracks_into = cueText(k), snap.props.name, snap.count, Book.later(ctx, book, after, k)
    if a.dry_run then
        foreseeBreaks(ctx, book, after, k, out.tracks_into)
        out.dry_run, out.would_stop, out.live_effect = true, problem and problem.message or held, effect()
        return out
    end
    Stage.keep(held)
    Stage.permit(ctx, effect(), a.allow_live)

    ctx:openUndo("MCP: delete cue " .. cueText(k))
    local target = { k = k, part = 0, action = "delete", before = Cue.record(snap), read = known or nil }
    if a.backup ~= false then target.backup = Backup.copy(ctx, seq, k, snap, true) end
    local entry = { kind = "cue", sequence = seq.no, targets = Json.array({ target }), behind = reachedFrom(book, k),
        summary = "Deleted sequence " .. seq.no .. " cue " .. cueText(k) .. (snap.props.name and " (" .. snap.props.name .. ")" or "") }
    local channels = {}
    for _, p in ipairs(snap.parts) do channels = union(channels, p.rows) end
    local behind, watched = breaksBehind(ctx, seq, book, k, channels), { { k = k, snap = snap } }
    for _, b in ipairs(behind) do
        watched[#watched + 1] = b
        book = Book.with(book, b.k, pageOf(b.k, b.snap))
    end
    local was = Stage.ready(ctx, seq, watched, effect, a.allow_live, function() Stage.keep(Stage.holds(ctx, seq, k, true)) end)
    Log.begin(ctx, entry, behind)
    local ok, err = pcall(deleteCue, ctx, seq, k)
    ctx.cleaning = true -- only the log and the answer are missing
    if Cue.find(seq, k) then target.after = target.before else target.gone = true end
    if ok then
        readBehind(ctx, seq, behind, channels, book)
        local written = writtenInto(ctx, behind, book)
        noteWritten(entry, written)
        tellWritten(ctx, written, out)
        after = steps[1].edit(book)
        for _, b in ipairs(behind) do after = Book.with(after, b.k, pageOf(b.k, b.after)) end
        out.tracks_into = Book.later(ctx, book, after, k)
        tellOpen(ctx, after, out.tracks_into)
    end
    Log.close(ctx, entry, ok, err)
    Stage.moved(ctx, seq, was, book, after)
    -- k without a fingerprint: the client forgets the cue.
    out.deleted, out.k, out.change_id, out.backup = true, k, entry.id, backupInfo(target.backup)
    return out
end)


-- ---- undo and recovery ------------------------------------------------------

-- Sets every field that is not as wanted. Parts that do not exist are left out.
local function putFields(ctx, seq, k, wanted)
    local h = Cue.need(seq, k)
    local now = fieldsOf(Cue.props(h))
    local function want(key)
        if wanted[key] ~= nil and not sameField(wanted[key], now[key]) then return wanted[key] end
        return nil
    end
    for _, p in ipairs(Cue.parts(h)) do
        local address, times = Cue.address(seq, k, p.no), {}
        local name, command, distance = want(p.no .. " name"), want(p.no .. " command"), want(p.no .. " tracking_distance")
        if name then Edit.text(ctx, p.h, address, "Name", name) end
        if command then Edit.text(ctx, p.h, address, "Command", command) end
        if distance then Edit.flag(ctx, p.h, address, "TrackingDistance", distance) end
        for _, pair in ipairs(Cue.TIMES) do
            local v = want(p.no .. " " .. pair[1])
            if type(v) == "number" then times[pair[1]] = v
            elseif v then Edit.unsetTime(ctx, p.h, address, pair[2], v) end
        end
        Edit.timing(ctx, seq, k, p.no, times)
    end
    for _, pair in ipairs(Cue.FLAGS) do
        local v = want(pair[1])
        if v then Edit.flag(ctx, h, Cue.address(seq, k), pair[2], v) end
    end
    local kind, time = wanted.trigger_type, wanted.trigger_time
    if kind and not (sameField(kind, now.trigger_type) and sameField(time, now.trigger_time)) then
        if pcall(Edit.checkTrigger, { type = kind }) then
            Edit.trigger(ctx, seq, k, { type = kind, time = tonumber(time) })
        end
    end
end

-- The parts of a backup as they were made, or nil when there is none, it is gone or somebody changed it.
-- Second result: { no, h } of the sequence that it is in.
local function backupParts(ctx, backup, print)
    if type(backup) ~= "table" or not backup.sequence then return nil end
    local b = { no = backup.sequence, h = Seq.find(ctx, backup.sequence) }
    local copy = b.h and Cue.find(b, backup.cue)
    local parts = copy and Cue.values(ctx, copy)
    if parts and Cue.valuesPrint(ctx, parts) == (backup.print or print) then return parts, b end
    return nil
end

-- What newer work on this cue an undo would lose, as a text, or nil.
--   fields: the properties that this change changed, with their old value
local function newerWork(t, snap, fields)
    if t.gone then return snap and "It was gone after this change, and somebody created it again." or nil end
    if not snap then return t.before and "Somebody deleted it since." or nil end
    local lost = {}
    if t.action ~= "properties" then
        if not snap.readable or t.after.unreadable then
            return "The console does not hand out its values, so I cannot tell whether somebody changed them since."
        end
        if snap.print.values ~= t.after.print.values then lost[1] = "values" end
    end
    local now, after = fieldsOf(snap.props), fieldsAfter(t.after)
    if t.before then
        for key in pairs(after) do if fields[key] == nil then after[key] = nil end end
    end
    for _, name in ipairs(fieldNames(after, now)) do lost[#lost + 1] = name end
    if #lost == 0 then return nil end
    return "Somebody changed it since (" .. table.concat(lost, ", ") .. ")."
        .. (lost[1] == "values" and snap.props["break"] and " It has a tracking break, so these can also be old values that MA3 wrote into it." or "")
end

-- What has to be done to the cue to undo a change. Nothing is changed here. Returns
--   k, snap:   the cue as it is now, nil when it does not exist
--   delete:    it did not exist before
--   source:    where the old values come from: "backup", "nothing" (there were none), or nil
--              when the values that are there are the old ones
--   old:       the parts it had, with their values
--   drop:      parts that it did not have before
--   wanted:    the properties that it should have afterwards, see fieldsOf. The others stay as they are
--   newer:     what somebody changed in the meantime, as a text, or nil
--   does:      the same in words;  problem: { code, message } why it must not be done
local function planUndo(ctx, seq, change, t, override)
    local h = Cue.find(seq, t.k)
    local snap = h and Cue.snapshot(ctx, h) or nil
    local name = "cue " .. cueText(t.k)
    local step = { k = t.k, t = t, snap = snap, drop = {}, wanted = {}, does = Json.array({}), onlyProps = t.action == "properties" }
    local function problem(code, message) step.problem = step.problem or { code = code, message = message } end

    -- Only what this change changed goes back. Properties that somebody else set stay.
    local fields = {}
    if t.before then
        local after = t.after and fieldsAfter(t.after) or {}
        for key, v in pairs(fieldsOf(t.before.props)) do
            if after[key] == nil or not sameField(v, after[key]) then fields[key] = v end
        end
    end

    local show = Station.network("ShowFile")
    local elsewhere = change.show and show and change.show ~= show
        and " It was made in the show " .. change.show .. ", and this is " .. show .. "." or ""
    if change.state == "started" or not (t.after or t.gone) then
        step.newer = "It is not known what the change did."
        if not override then
            problem("interrupted", "This change was interrupted, so it is not known what it did to " .. name .. ". Nothing was undone. Look at the cue; "
                .. "override=True puts the old state back." .. elsewhere)
        end
    else
        step.newer = newerWork(t, snap, fields)
        if step.newer and not override then
            problem("changed", "Undoing this would lose newer work on " .. name .. " in sequence " .. seq.no .. ". " .. step.newer .. elsewhere
                .. " Nothing was undone. Read the cue; override=True puts the old state back anyway.")
        end
    end

    if not t.before then
        step.delete = snap ~= nil
        if snap then step.does[1] = "delete " .. name end
        return step
    end
    if step.onlyProps and not snap then
        problem("not_found", "C" .. name:sub(2) .. " does not exist any more, so its properties cannot be put back.")
        return step
    end

    if not step.onlyProps then
        local had, kept = {}, {}
        for _, p in ipairs(t.before.props.parts or {}) do had[math.floor(p.part)] = true end
        for _, p in ipairs(snap and snap.parts or {}) do
            if had[p.no] then kept[#kept + 1] = p else step.drop[#step.drop + 1] = p.no end
        end
        step.old = kept
        if not snap or not snap.readable or t.before.unreadable or Cue.valuesPrint(ctx, kept) ~= t.before.print.values then
            step.old = backupParts(ctx, t.backup, t.before.print.values)
            if step.old then
                step.source = "backup"
                step.does[#step.does + 1] = (snap and "put the old values of " .. name .. " back" or "bring " .. name .. " back")
                    .. " from the backup (sequence " .. t.backup.sequence .. " cue " .. cueText(t.backup.cue) .. ")"
            elseif t.before.values == 0 and not t.before.unreadable then
                step.source, step.old = "nothing", {}
                step.does[#step.does + 1] = snap and "take all values out of " .. name .. ", which had none" or "create " .. name .. " again, without values"
            elseif t.backup then
                problem("no_backup", "The backup of " .. name .. " (sequence " .. t.backup.sequence .. " cue " .. cueText(t.backup.cue)
                    .. ") is gone or was changed, so the cue cannot be put back. It also changes together with a group or preset that it uses: "
                    .. "when one of them was changed or deleted later, undo that first.")
            else
                problem("no_backup", "There is no backup of " .. name .. " from before this change, so it cannot be put back.")
            end
        end
        for _, no in ipairs(step.drop) do step.does[#step.does + 1] = "delete part " .. no .. " of " .. name end
    end

    -- A copy brings the properties from the time of the backup along. Those that somebody else changed
    -- since are set again after it.
    local now = snap and fieldsOf(snap.props) or {}
    for key, v in pairs(step.source and now or {}) do step.wanted[key] = v end
    for key, v in pairs(snap and fields or fieldsOf(t.before.props)) do step.wanted[key] = v end
    if step.wanted.trigger_type or step.wanted.trigger_time then -- they are set together
        step.wanted.trigger_type = step.wanted.trigger_type or now.trigger_type
        step.wanted.trigger_time = step.wanted.trigger_time or now.trigger_time
    end
    if snap then
        local names = fieldNames(step.wanted, now)
        if #names > 0 then step.does[#step.does + 1] = "set " .. table.concat(names, ", ") .. " of " .. name .. " back" end
    end
    return step
end

-- What is still to be done of an undo, one command after the other, see Stage.
--   snap: the cue as it is now. The old values may be in it already.
local function undoSteps(ctx, step, snap)
    local k, first = step.k, { k = step.k }
    if step.delete then return { withoutCue(k) } end
    if #step.does == 0 then return {} end

    local now, wanted = snap and fieldsOf(snap.props) or {}, {}
    for _, name in ipairs(fieldNames(step.wanted, now)) do
        if name == "trigger_type" or name == "trigger_time" then
            first.trigger = true
        elseif name ~= "name" and name ~= "command" then
            first.touches = true
        end
    end
    for _, fields in ipairs({ now, step.wanted }) do for key, v in pairs(fields) do wanted[key] = v end end
    if first.trigger or not snap then first.trigger = { type = wanted.trigger_type, time = wanted.trigger_time } end

    -- The cue as it looks after each command.
    --   edited, taken: see Book.stored;  silent: see Stage
    local out = { first }
    local function page(parts, fields, silent, edited, taken)
        local new = pageWith(k, parts, fields)
        new.edited, new.taken = edited, taken
        out[#out + 1] = { k = k, silent = silent, edit = function(book) return Book.with(book, k, new) end }
    end
    local kept, extra, drop = {}, {}, setOf(step.drop)
    for _, p in ipairs(snap and snap.parts or {}) do table.insert(drop[p.no] and extra or kept, p) end
    local restores, taken = step.source and not step.restored, nil
    local copied = restores and step.source == "backup" and fieldsOf(step.t.before.props) or now
    if restores and step.source == "nothing" then
        taken = {}
        for _, p in ipairs(kept) do taken = union(taken, p.rows) end
    end
    if restores then kept = step.old end
    -- Also when the values stay the same: with another part they get another fade.
    if snap and (restores or #extra > 0) then first.touches = true end
    -- The old values come first. The parts that were not there before may stay until they are deleted.
    local function with(more)
        local all = {}
        for _, list in ipairs({ kept, more }) do for _, p in ipairs(list) do all[#all + 1] = p end end
        table.sort(all, function(a, b) return a.no < b.no end)
        return all
    end
    if restores then page(with(extra), copied, step.source == "backup", nil, taken) end
    while #extra > 0 do
        local gone = table.remove(extra, 1)
        page(with(extra), copied, false, gone.no)
    end
    page(kept, wanted)
    return out
end

-- The cues that an undo changes, as they were and as they are now: { [k] = { was, now, why, base } }
--   why:  see behindCue
--   base: the cue as it was when the undo itself began, when something was put into it before, see putBack
local function noteTouched(touched, k, was, now, why)
    touched[k] = touched[k] or { was = was, why = why }
    touched[k].now = now
end

-- Runs a command that changes the values of cue k when everything is still as this request knows it, and
-- notes what MA3 writes into the cues behind it.
--   snap:  the cue before;  what: see Cue.unchanged;  steps: what the command does, see Stage
--   last:  see Stage.ready;  touched: see noteTouched
-- Returns where the sequence was, see Stage.moved.
local function changeValues(ctx, seq, k, snap, what, steps, touched, allowLive, command, last)
    local book, channels, watched = Book.open(ctx, seq), {}, { { k = k, snap = snap, what = what } }
    local now = book
    for _, s in ipairs(steps) do
        if s.edit then
            local after = s.edit(now)
            if not s.silent then channels = union(channels, Book.noticed(ctx, now, after, k)) end
            now = after
        end
    end
    local behind = breaksBehind(ctx, seq, book, k, channels)
    for _, b in ipairs(behind) do watched[#watched + 1] = b end
    local was = Stage.ready(ctx, seq, watched, function(quick) return Stage.effect(ctx, seq, steps, { quick = quick }) end, allowLive, last)
    Log.expect(ctx, watched)
    command()
    readBehind(ctx, seq, behind, channels, book)
    for _, b in ipairs(behind) do noteTouched(touched, b.k, b.snap, b.after, "break") end
    return was
end

-- Does what planUndo found. Returns the cue afterwards, nil when it is gone, and where the sequence was,
-- see Stage.moved.
--   touched: see noteTouched
local function doUndo(ctx, seq, step, touched, allowLive)
    local k, t, snap, was = step.k, step.t, step.snap, nil
    local address = Cue.address(seq, k)
    local function look()
        local h = Cue.find(seq, k)
        snap = h and Cue.snapshot(ctx, h) or nil
        return snap
    end
    local function watched(command, last)
        local now = changeValues(ctx, seq, k, snap, step.onlyProps and "props" or nil, undoSteps(ctx, step, snap), touched, allowLive, command, last)
        was = was or now -- where it was before the first command
    end
    if step.delete then
        watched(function() deleteCue(ctx, seq, k) end, function() Stage.keep(Stage.holds(ctx, seq, k, true)) end)
        return nil, was
    end
    if #step.does == 0 then return snap, nil end

    -- Runs one command that changes the cue, and returns the cue afterwards. Nobody else can do
    -- anything in the frame of the command. So a property that is different when I look at the cue
    -- was set by somebody else and stays, unless the console took a moment to copy it.
    --   source: the cue that is copied
    local theirs = {} -- the values that these properties would have after the undo
    local function fields(h) return h and fieldsOf(Cue.props(h)) or {} end
    local function change(command, source)
        local then_, set = {}, {}
        watched(function()
            command()
            then_ = fields(Cue.find(seq, k))
            ctx:pause()
        end)
        local now, copied = look() and fieldsOf(snap.props) or {}, fields(source)
        for key, v in pairs(then_) do
            if now[key] ~= nil and not sameField(now[key], v) and not sameField(now[key], copied[key]) then set[key] = true end
        end
        if set.trigger_type or set.trigger_time then set.trigger_type, set.trigger_time = true, true end -- they belong together
        for key in pairs(set) do
            theirs[key], step.wanted[key] = theirs[key] or step.wanted[key] or then_[key], now[key]
        end
        return snap
    end

    -- The old values come back before anything goes away, so that no fixture is without a value
    -- in between.
    if step.source == "backup" then
        local from = { no = t.backup.sequence, h = Seq.find(ctx, t.backup.sequence) }
        local source = Cue.find(from, t.backup.cue)
        change(function() copyCue(ctx, Cue.address(from, t.backup.cue), source, address, snap ~= nil, true) end, source)
    elseif step.source == "nothing" then
        -- An overwrite with an empty programmer takes the values out, and a store creates an empty cue.
        Preview.run(ctx, "emptying cue " .. cueText(k), function()
            local parts = t.before.props.parts or {}
            for _, p in ipairs(parts) do
                local no = math.floor(p.part)
                local there = false
                for _, q in ipairs(snap and snap.parts or {}) do there = there or q.no == no end
                change(function() Edit.store(ctx, seq, k, #parts > 1 and no or nil, there and "overwrite" or nil, false) end)
            end
        end, function() return "The values were taken out of cue " .. cueText(k) .. "." end)
    end
    if step.source and not snap then fail("not_restored", "MA3 said OK, but cue " .. cueText(k) .. " does not exist afterwards.") end
    step.restored = true
    for _, no in ipairs(step.drop) do
        local there = false
        for _, p in ipairs(snap.parts) do there = there or p.no == no end
        if there and not change(function() ctx:cmd("Delete " .. Cue.address(seq, k, no) .. " /NoConfirmation", true) end) then
            fail("changed", "Cue " .. cueText(k) .. " was deleted by someone else while I was putting it back.")
        end
    end
    -- MA3 drops what a recipe makes from the copy of a part as long as another part of the cue makes the same.
    if step.source == "backup" and #snap.parts > 0 and snap.print.values ~= t.before.print.values then
        local from = { no = t.backup.sequence, h = Seq.find(ctx, t.backup.sequence) }
        local source, recipes = Cue.find(from, t.backup.cue), false
        for _, p in ipairs(source and Cue.parts(source) or {}) do recipes = recipes or Cue.recipes(ctx, p.h) ~= nil end
        if recipes then change(function() copyCue(ctx, Cue.address(from, t.backup.cue), source, address, true, true) end, source) end
    end
    if next(fieldNames(step.wanted, fieldsOf(snap.props))) ~= nil then
        watched(function() putFields(ctx, seq, k, step.wanted) end)
        look()
        if not snap then fail("changed", "Cue " .. cueText(k) .. " was deleted by someone else while I was putting it back.") end
    end

    if not step.onlyProps and not snap.readable then
        ctx:warn("The console does not hand out the values of cue " .. cueText(k) .. ", so I could not check that they are the old ones. Please look at the cue.")
    elseif not step.onlyProps and snap.print.values ~= t.before.print.values then
        if not Cue.sameValues(snap.parts, step.old) then
            fail("not_restored", "Cue " .. cueText(k) .. " does not hold the same values as before."
                .. (t.backup and " The backup is sequence " .. t.backup.sequence .. " cue " .. cueText(t.backup.cue) .. "." or ""))
        end
        ctx:warn("The values of cue " .. cueText(k) .. " are back, but not every detail of them (for example a recipe, or times per fixture). Please check the cue.")
    end
    local wrong = fieldNames(step.wanted, fieldsOf(snap.props))
    if #wrong > 0 then
        ctx:warn("Not everything about cue " .. cueText(k) .. " could be put back. Please check: " .. table.concat(wrong, ", ") .. ".")
    end
    if next(theirs) ~= nil then
        snap.left = theirs
        ctx:warn(OTHERS:format("cue " .. cueText(k), table.concat(namesOf(theirs), ", ")))
    end
    return snap, was
end

-- How the values of a copy come back into cue k, or nil when the copy is gone or somebody changed it:
--   k, snap:  the cue as it is now;  why: see behindCue
--   backup:   the copy;  parts: what is in it;  from: the sequence that it is in
--   step:     what putting them back does, see Stage
local function fromCopy(ctx, k, snap, backup, why)
    local parts, from = backupParts(ctx, backup)
    if not parts then return nil end
    local new = pageWith(k, parts, fieldsOf(snap.props))
    return { k = k, snap = snap, why = why, backup = backup, parts = parts, from = from,
        step = { k = k, silent = true, edit = function(book) return Book.with(book, k, new) end } }
end

-- When an undo is undone, the values have to come back that it took out of other cues, see takeBack. The
-- copies that were made of those cues before that have them. Returns a list, see fromCopy, and a list of the
-- cues where that does not work any more, because somebody changed the cue or the copy.
local function planBack(ctx, seq, change)
    local out, lost = {}, {}
    for _, w in ipairs(change.taken_back or {}) do
        local k = math.floor(w.k)
        local h = Cue.find(seq, k)
        local snap = h and Cue.snapshot(ctx, h) or nil
        local b = snap and snap.print.values == w.print and not Obj.locked(h) and fromCopy(ctx, k, snap, w.backup, w.why)
        if b then out[#out + 1] = b elseif snap then lost[#lost + 1] = w end
    end
    return out, lost
end

-- Puts such values back. That comes before the undo itself: nothing looks different from them then. MA3 does not
-- do that by itself, because the undo copies the cue and it writes nothing into others after a copy.
local function putBack(ctx, seq, b, touched, allowLive)
    changeValues(ctx, seq, b.k, b.snap, nil, { b.step }, touched, allowLive, function()
        for _, p in ipairs(b.parts) do copyPart(ctx, Cue.address(b.from, b.backup.cue), Cue.address(seq, b.k), p.no, true) end
        ctx:pause()
        putFields(ctx, seq, b.k, fieldsOf(b.snap.props)) -- the copy goes by another name
    end)
    local now = Cue.snapshot(ctx, Cue.need(seq, b.k))
    if not Cue.sameValues(now.parts, b.parts) then
        ctx:warn("Cue " .. cueText(b.k) .. " does not hold all of the values that kept it as it was before this change. Please check the cue.")
    end
    noteTouched(touched, b.k, b.snap, now, b.why)
    touched[b.k].base = now
end

-- What MA3 wrote into a cue by itself because of an undo: the channels as a set.   cue: see noteTouched
local function writtenNow(cue)
    local base = cue and (cue.base or cue.was)
    local out, had = {}, Cue.rowsOf(base, Cue.first(base))
    for ui in pairs(cue and Cue.rowsOf(cue.now, Cue.first(cue.now)) or {}) do if not had[ui] then out[ui] = true end end
    return out
end

-- Which values of cue k have to go so that it looks as if a change had never been made. MA3 wrote them
-- by itself: because of the change, or because it is undone now. But values that somebody changed stay,
-- and those that keep out what somebody did in the meantime. And a cue that got its tracking break
-- after the change goes on looking as it does.
--   book:  the sequence as it is after the undo itself, see Book;  change: see Log
--   fresh: what MA3 wrote into the cue because of the undo, see writtenNow
-- Returns their channels as a set, and how many that the change caused have to stay.
local function superfluous(ctx, book, change, k, fresh)
    local rows, out, noted, looks, n = Book.rows(ctx, book, k), {}, {}, {}, 0
    local function notes(list, run)
        for _, w in ipairs(list or {}) do
            for note in tostring(w.k == k and w.rows or ""):gmatch("%S+") do run(note) end
        end
    end
    local page = Book.find(book, k)
    local reached = not (page and page.breaks)
    for _, b in ipairs(change.behind or {}) do reached = reached or b == k end
    if reached then
        local back = {} -- this undoes an undo, and that one took these out
        notes(change.taken_back, function(note)
            local ui, half = note:match("^(%d+)(r?):")
            back[tonumber(ui) + (half == "r" and Value.RELATIVE or 0)] = true
        end)
        for ui in pairs(fresh) do if rows[ui] and not back[ui] then out[ui] = true end end
    end

    notes(change.written, function(note)
        local value, look = note:match("^([^~]+)~?(.*)$")
        noted[value] = look
    end)
    for ui, v in pairs(rows) do
        local look = not fresh[ui] and noted[noteOf(ctx, ui, v)]
        if look then out[ui], looks[ui], n = true, look, n + 1 end
        ctx:work(1)
    end
    -- Without them the cue has to look as it does with them, or as it did before the change.
    local without = Book.look(ctx, Book.removed(ctx, book, k, out), k, looks)
    for ui, look in pairs(looks) do
        local e = without[ui]
        if not Book.same(e and e.v, not rows[ui].release and rows[ui] or nil) and lookNote(e) ~= look then out[ui] = nil end
    end
    for ui in pairs(out) do if not fresh[ui] then n = n - 1 end end
    return out, n
end

-- Puts "At Remove" on these channels in the Preview programmer, and nothing else. When that is merged
-- into a cue it takes them out, and each half of a channel for itself. (Store /Remove would also take the
-- relative value along with the absolute one.) Returns what is active, see Edit.verify.
local function activate(ctx, pv, channels)
    local absolute, relative, fixtures, want, expected = {}, {}, {}, {}, {}
    for ui in pairs(channels) do
        fixtures[Channel.info(ctx, ui).sf] = true
        if ui % 1 == 0 then absolute[ui] = true else relative[ui] = true end
    end
    local reach = channelsOn(ctx, Fixture.reach(ctx, fixtures))
    ctx:hold(function()
        local before = rowsOn(ctx, reach)
        pv.free(reach, before)
        Prog.each(ctx, absolute, function(names) ctx:cmd("Attribute " .. names .. " At Absolute Remove") end)
        Prog.each(ctx, relative, function(names) ctx:cmd("Attribute " .. names .. " At Relative Remove") end)
        local rows = rowsOn(ctx, reach)
        for ui in pairs(union(absolute, relative)) do if rows[ui] and rows[ui].active then want[ui] = { value = rows[ui] } end end
        tidy(ctx, reach, before, want)
        rows = rowsOn(ctx, reach)
        for ui in pairs(want) do expected[ui] = rows[ui] and rows[ui].active and { value = rows[ui] } or nil end
    end)
    pv.put(valuesOf(expected))
    return expected
end

-- Takes these values out of the first part of a cue. MA3 can damage other values of the cue then, when the two
-- halves of a channel are in different parts. Returns the cue in that case.
--   snap: the cue as it is;  touched: see noteTouched
local function takeOut(ctx, seq, k, snap, set, touched, allowLive)
    local first = Cue.first(snap)
    return (Preview.run(ctx, "taking values out of cue " .. cueText(k) .. " in sequence " .. seq.no .. " that MA3 had written by itself", function(pv)
        local active, after, left = activate(ctx, pv, set), nil, nil
        for ui in pairs(set) do if not active[ui] then set[ui] = nil end end
        if next(set) == nil then return end
        local step = { k = k, edit = function(book) return Book.removed(ctx, book, k, set) end }
        changeValues(ctx, seq, k, snap, nil, { step }, touched, allowLive, function()
            Edit.store(ctx, seq, k, (#snap.parts > 1 or first > 0) and first or nil, "merge", false)
            ctx:waitFor(0.5, function()
                ctx:pause()
                local h = Cue.find(seq, k)
                after, left = h and Cue.snapshot(ctx, h) or nil, 0
                for ui in pairs(set) do if Cue.rowsOf(after, first)[ui] then left = left + 1 end end
                return left == 0
            end)
        end, function() stillThere(ctx, { expected = active }) end)
        noteTouched(touched, k, snap, after)
        local lost = 0
        for _, p in ipairs(snap.parts) do
            local now = Cue.rowsOf(after, p.no)
            for ui, v in pairs(p.rows) do if not (p.no == first and set[ui]) and not Value.stored(v, now[ui]) then lost = lost + 1 end end
            for ui in pairs(now) do if not p.rows[ui] then lost = lost + 1 end end
        end
        if left > 0 then
            ctx:warn(left .. " of the values that MA3 had written into cue " .. cueText(k) .. " could not be taken out. Please look at it.")
        end
        return lost > 0 and after or nil
    end))
end

-- Goes through the cues that a change made MA3 write into, and takes out what is not needed any more, see
-- superfluous. From the first one on, because then nothing that follows depends on what is still to go.
--   touched: see noteTouched;  backups: copies of the cues from before the undo: { [k] = backup }
--   entry:   of the undo in the change log. When this stops with an error, its to_take_back has the notes
--            about what is still there
local function takeBack(ctx, seq, change, at, touched, backups, a, entry)
    while true do
        local k, note
        local function consider(n) if n > at and (not k or n < k) then k = n end end
        for _, w in ipairs(change.written or {}) do consider(math.floor(w.k)) end
        for n in pairs(touched) do consider(n) end
        entry.to_take_back = nil
        if not k then return end
        at = k
        for _, w in ipairs(change.written or {}) do
            if w.k == k then note = w end
            if w.k >= k then
                local left = { backup = backups[w.k] }
                for key, v in pairs(w) do left[key] = v end
                entry.to_take_back = entry.to_take_back or Json.array({})
                table.insert(entry.to_take_back, left)
            end
        end
        local h = Cue.find(seq, k)
        if h then
            local snap, fresh = Cue.snapshot(ctx, h), writtenNow(touched[k])
            local set, stay = superfluous(ctx, Book.with(Book.open(ctx, seq), k, pageOf(k, snap)), change, k, fresh)
            if note and not note.rows then
                ctx:warn("The " .. math.floor(note.values) .. " values that this change made MA3 write into cue " .. cueText(k) .. " are still there. There were too many to note them.")
            elseif stay > 0 then
                ctx:warn(stay .. " of the values that this change made MA3 write into cue " .. cueText(k) .. " are still there, because without them it would look different by now.")
            end
            if next(set) ~= nil then
                checkEditable(seq, k)
                local damaged = takeOut(ctx, seq, k, snap, set, touched, a.allow_live)
                local b = damaged and fromCopy(ctx, k, damaged, backups[k], touched[k].why)
                if b then
                    putBack(ctx, seq, b, touched, a.allow_live)
                    ctx:warn("The values that this change made MA3 write into cue " .. cueText(k) .. " are still there. MA3 damaged other values of this cue when I took them out, so I put it back as it was.")
                elseif damaged then
                    ctx:warn("MA3 damaged other values of cue " .. cueText(k) .. " when I took out what it had written into it, and there is no copy of the cue. Please look at it.")
                end
            end
        end
    end
end

-- The fingerprints for the client after an undo. When it had read the cue before the change, it
-- knows what came back. Otherwise it has to read the cue again.
local function knownAgain(ctx, change, step, after)
    local before = step.t.before
    if not after or not before or not step.t.read or change.by ~= ctx.clientId then return nil end
    local function same(what) return after.print[what] == before.print[what] and before.print[what] or "?" end
    return { props = same("props"), values = not step.onlyProps and same("values") or nil }
end

-- What an undo is called in the change log. Undoing an undo is a redo.
local function undoneText(summary)
    local again = tostring(summary):match("^Undid: (.*)$")
    return again and "Redid: " .. again or "Undid: " .. tostring(summary):gsub("^Redid: ", "")
end

operation("change.undo", "program", "the undo", function(ctx, a)
    Preview.needClean()
    local change = Log.find(ctx, tostring(a.id or ""))
    -- An undo that could not take everything out of other cues goes on there when it is asked for again.
    local rest = change.undone_by and Log.find(ctx, change.undone_by)
    if rest and not rest.to_take_back then fail("already_undone", "Change " .. change.id .. " was undone already, by change " .. change.undone_by .. ".") end
    if Thing.undo[change.kind] then return Thing.undo[change.kind](ctx, change, a) end
    local t = change.kind == "cue" and type(change.targets) == "table" and change.targets[1]
    if not t then fail("cannot_undo", "This kind of change cannot be undone here. It was: " .. tostring(change.summary) .. ".") end
    local seq = Seq.resolve(ctx, change.sequence)
    Thing.moved(ctx, change, seq)
    checkEditable(seq, t.k)
    local step
    if rest then
        local h = Cue.find(seq, t.k)
        step = { k = t.k, t = t, snap = h and Cue.snapshot(ctx, h) or nil, drop = {}, wanted = {}, does = Json.array({}) }
        change = setmetatable({ written = rest.to_take_back }, { __index = change })
    else
        step = planUndo(ctx, seq, change, t, a.override)
    end
    local problem, back, lost, steps = step.problem, {}, {}, {}
    if not problem and not rest then
        back, lost = planBack(ctx, seq, change)
        for _, b in ipairs(back) do steps[#steps + 1] = b.step end
        for _, s in ipairs(undoSteps(ctx, step, step.snap)) do steps[#steps + 1] = s end
    end
    local effect = #steps > 0 and Stage.effect(ctx, seq, steps) or nil
    local held = #steps > 0 and step.delete and Stage.holds(ctx, seq, step.k) or nil
    local out, before = sequenceHead(seq), Book.open(ctx, seq)
    out.summary, out.does = change.summary, Json.array({})
    for _, does in ipairs(step.does) do table.insert(out.does, does) end
    for _, b in ipairs(back) do table.insert(out.does, "put the values back into cue " .. cueText(b.k) .. " that keep it as it was") end
    for _, w in ipairs(lost) do
        ctx:warn("The values that kept cue " .. w.cue .. " as it was" .. (w.why == "cue_only" and " (cue_only)" or "")
            .. " cannot be put back, because somebody changed that cue since or there is no copy of it. See tracks_into.")
    end
    if a.dry_run then
        local after, noted = before, {}
        back = Json.array({})
        for _, s in ipairs(steps) do after = Book.apply(ctx, after, s) end
        for _, w in ipairs(change.written or {}) do noted[w.k] = true end
        for _, page in ipairs(problem and {} or before.pages) do
            local k = page.k
            if k > t.k and (noted[k] or Book.find(after, k) ~= page) then
                local fresh, n = addedTo(ctx, before, after, k), 0
                local set = superfluous(ctx, after, change, k, fresh)
                for ui in pairs(set) do if not fresh[ui] then n = n + 1 end end
                if n > 0 then back[#back + 1] = { cue = cueText(k), values = n } end
                after = Book.apply(ctx, after, { k = k, edit = function(book) return Book.removed(ctx, book, k, set) end })
            end
        end
        out.tracks_into = Book.later(ctx, before, after, t.k)
        foreseeBreaks(ctx, before, after, t.k, out.tracks_into)
        out.would_take_back = #back > 0 and back or nil
        out.dry_run, out.would_stop, out.live_effect = true, problem and problem.message or held, effect
        return out
    end
    if problem then fail(problem.code, problem.message) end
    Stage.keep(held)
    Stage.permit(ctx, effect, a.allow_live)
    -- This one needs Preview. Find out now whether that works, not when half of the undo is done.
    if step.source == "nothing" then Preview.run(ctx, "preparing the undo", function() end) end

    -- The cue as it is now is kept too, so that the undo can be undone. And those that MA3 wrote into.
    ctx:openUndo("MCP: undo " .. change.id)
    local target = { k = t.k, part = t.part, action = step.onlyProps and "properties" or "undo", before = Cue.record(step.snap) }
    local entry = rest or { kind = "cue", undo_of = change.id, sequence = seq.no, targets = Json.array({ target }), summary = undoneText(change.summary),
        behind = not step.onlyProps and reachedFrom(before, step.k) or nil }
    local function copied(k, snap)
        local ok, copy = pcall(Backup.copy, ctx, seq, k, snap, true)
        if ok then return copy end
        if step.newer or type(copy) ~= "table" or not (copy.code == "backup_failed" or copy.code == "preview_in_use") then error(copy, 0) end
        -- Only this server's own edit goes away, so this is no reason to refuse. What the message
        -- says after its first sentence is about an edit that stops there.
        local why = copy.code == "preview_in_use" and "There are values in the Preview programmer that are not from me." or copy.message:match("^(.-%.)%s") or copy.message
        ctx:warn("Cue " .. cueText(k) .. " was not copied before the undo, so the undo itself cannot be undone" .. (k ~= step.k and " completely" or "") .. ". " .. why)
    end
    if a.backup ~= false and not step.onlyProps and #step.does > 0 then target.backup = copied(step.k, step.snap) end
    local backups = {}
    for _, w in ipairs(a.backup ~= false and change.written or {}) do
        local k = math.floor(w.k)
        local h = w.rows and Cue.find(seq, k)
        if h then backups[k] = w.backup or copied(k, Cue.snapshot(ctx, h)) end
    end
    Log.begin(ctx, entry)
    local touched, prints, was = {}, Json.array({}), nil
    noteTouched(touched, step.k, step.snap, step.snap)
    local ok, err = pcall(function()
        for _, b in ipairs(back) do putBack(ctx, seq, b, touched, a.allow_live) end
        local now
        now, was = doUndo(ctx, seq, step, touched, a.allow_live)
        target.after, target.gone = Cue.record(now), not now or nil
        noteTouched(touched, step.k, step.snap, now)
        if not rest then prints[1] = { k = step.k, print = knownAgain(ctx, change, step, now) } end
    end)
    if ok then
        local okBack, problems = pcall(takeBack, ctx, seq, change, step.k, touched, backups, a, entry)
        if not okBack then
            ctx:warn("Values that MA3 wrote into other cues because of this change are still there: " .. (type(problems) == "table" and problems.message or tostring(problems))
                .. " The undo itself was made." .. (entry.to_take_back and " To take them out as well, call ma3_undo_change(\"" .. change.id .. "\") again when that is solved." or ""))
        end
    end
    ctx.cleaning = true -- only the log and the answer are missing
    -- What an interrupted change did to other cues was not noted any more.
    local unclear = Json.array({})
    for _, e in ipairs(change.state == "started" and change.expected or {}) do
        local h = e.k ~= step.k and Cue.find(seq, e.k)
        if h and Cue.snapshot(ctx, h).print.values ~= e.print then table.insert(unclear, cueText(e.k)) end
    end
    if #unclear > 0 then
        ctx:warn("The change was interrupted while MA3 was working on other cues too. Please look at cue " .. table.concat(unclear, ", ")
            .. ": it is not as it was before, and I do not know which values in it are from that change.")
    end
    -- What is different in the cues behind it.
    pcall(function()
        for k, cue in pairs(touched) do before = Book.with(before, k, pageOf(k, cue.was)) end
        local written, taken = {}, Json.array({})
        for _, k in ipairs(sortedKeys(touched)) do
            local cue = touched[k]
            if k ~= step.k and cue.now then
                local new, gone = difference(ctx, k, cue.was, cue.now, before), difference(ctx, k, cue.now, cue.was)
                if new then new.why, written[#written + 1] = cue.why, new end
                if gone then
                    gone.why, gone.backup, gone.print, taken[#taken + 1] = cue.why, backups[k], cue.now.print.values, gone
                    for _, w in ipairs(change.written or {}) do if w.k == k then gone.why = w.why end end
                end
            end
        end
        noteWritten(entry, written)
        noteWritten(entry, change.to_take_back or {}) -- this undoes an undo that could not take them out
        tellWritten(ctx, written, out)
        for _, w in ipairs(taken) do
            entry.taken_back, out.taken_back = entry.taken_back or Json.array({}), out.taken_back or Json.array({})
            table.insert(entry.taken_back, w)
            table.insert(out.taken_back, { cue = w.cue, k = w.k, values = w.values, backup = backupInfo(w.backup) })
        end
    end)
    if ok then
        local after = before
        for k, cue in pairs(touched) do after = Book.with(after, k, pageOf(k, cue.now)) end
        out.tracks_into = Book.later(ctx, before, after, step.k)
        -- What was not kept out when the change was made comes back now, and that is as it should be.
        if not change.behind then tellOpen(ctx, after, out.tracks_into) end
        local now, trigger = touched[step.k].now, nil
        if now and not (step.snap and step.snap.props.trigger_type == now.props.trigger_type and Obj.sameTime(step.snap.props.trigger_time, now.props.trigger_time)) then
            trigger = step.k
        end
        if was then Stage.moved(ctx, seq, was, before, after, step.k, trigger) end
    else
        pcall(function()
            local h = Cue.find(seq, step.k)
            target.after, target.gone = h and Cue.record(Cue.snapshot(ctx, h)) or nil, not h or nil
        end)
        if type(err) == "table" and ctx.touched then
            err.message = err.message .. " The undo is not complete. Look at the cue. To go on, repeat it with override=True; to go back, undo change " .. entry.id .. "."
        end
    end
    Log.close(ctx, entry, ok, err)
    out.undone, out.change_id, out.prints = change.id, entry.id, prints
    return out
end)

operation("recover", "program", "the recovery", function(ctx, a) return Preview.recover(ctx, a.override == true) end)


-- ---- executors --------------------------------------------------------------

-- An executor has no name of its own. It shows the name of what is on it, and labeling the
-- executor renames that object, wherever it is used.
local function labelExecutor(ctx, address, name)
    local target = assignedTo(Obj.at(address))
    local before = target and Obj.name(target)
    ctx:cmd("Label " .. address .. ' "' .. name .. '"', true)
    ctx:pause()
    local shown, now = Obj.name(Obj.at(address)), target and Obj.name(target)
    if now == before then
        if shown ~= name then fail("not_applied", "MA3 said OK, but " .. address .. " is still called \"" .. tostring(shown) .. "\".") end
        return shown, nil
    end
    local renamed = { object = tostring(Obj.class(target)) .. " " .. tostring(Obj.no(target)), from = before, to = now }
    ctx:warn("An executor shows the name of what is on it, so this renamed " .. renamed.object .. " from \"" .. tostring(before)
        .. "\" to \"" .. tostring(now) .. "\" everywhere, also for the other users.")
    return now, renamed
end

operation("exec.assign", "program", "the assignment", function(ctx, a)
    local kind = tostring(a.object_type or "")
    if not kind:match("^[A-Za-z]+$") then fail("bad_argument", "The object type must be one word, for example Sequence or Macro.") end
    local number = integer(a.object_number, "The object number", 1, 999999)
    local address = executorAddress(a)
    local source = Obj.at(kind .. " " .. number)
    if not source then fail("not_found", kind .. " " .. number .. " does not exist.") end

    local exec = Obj.at(address)
    local old = exec and assignedTo(exec)
    local before = old and { class = Obj.class(old), no = Obj.no(old), name = Obj.name(old) } or nil
    local same = old and Obj.addr(old) == Obj.addr(source) or false
    if old and not same then
        if not a.override then
            fail("occupied", address .. " already holds " .. tostring(before.class) .. " \"" .. tostring(before.name)
                .. "\". Nothing was changed. Choose a free executor, or pass override=True to replace it.")
        end
        if Seq.runs(exec) or Seq.runs(old) then
            Mode.require("full", "replacing " .. tostring(before.name) .. ", which is running on " .. address .. ",")
        end
    end
    local name, label, renamed = cleanName(a.name), nil, nil
    ctx:openUndo("MCP: assign " .. address)
    local entry = Log.begin(ctx, { kind = "executor", address = address, before = before, after = { class = kind, no = number, name = Obj.name(source) },
        summary = "Assigned " .. kind .. " " .. number .. " to " .. address })
    local ok, err = pcall(function()
        if not same then ctx:cmd("Assign " .. kind .. " " .. number .. " At " .. address .. " /NoConfirmation", true) end
        ctx:pause()
        local now = Obj.at(address)
        local target = now and assignedTo(now)
        if not target or Obj.addr(target) ~= Obj.addr(source) then
            fail("not_applied", "MA3 said OK, but " .. address .. " does not hold " .. kind .. " " .. number .. ".")
        end
        if name then
            label, renamed = labelExecutor(ctx, address, name)
            entry.renamed = renamed
        end
    end)
    Log.close(ctx, entry, ok, err)
    return { address = address, assigned = kind .. " " .. number, name = Obj.name(source), label = label, renamed = renamed,
        replaced = not same and before or nil, change_id = entry.id }
end)

operation("exec.label", "program", "the label", function(ctx, a)
    local address, name = executorAddress(a), cleanName(a.name)
    if not name then fail("bad_argument", "A name is needed.") end
    local exec = Obj.at(address)
    if not exec then fail("not_found", address .. " is empty.") end
    local before, label, renamed = Obj.name(exec), nil, nil
    ctx:openUndo("MCP: label " .. address)
    local entry = Log.begin(ctx, { kind = "executor", address = address, before = { name = before }, after = { name = name },
        summary = "Labeled " .. address .. " \"" .. name .. "\", which was called \"" .. tostring(before) .. "\"" })
    local ok, err = pcall(function()
        label, renamed = labelExecutor(ctx, address, name)
        entry.renamed = renamed
    end)
    Log.close(ctx, entry, ok, err)
    return { address = address, name = label, before = before, renamed = renamed, change_id = entry.id }
end)


-- ---- playback (mode "full" only) --------------------------------------------

local ACTIONS = { go = "Go+", ["go+"] = "Go+", next = "Go+", back = "Go-", ["go-"] = "Go-", prev = "Go-",
    off = "Off", top = "Top", pause = "Pause", toggle = "Toggle", on = "On", flash = "Flash" }

local function actionWord(action)
    local word = ACTIONS[lower(action or "go")]
    if not word then fail("bad_argument", "Unknown action \"" .. tostring(action) .. "\". Use go, back, off, top, pause, toggle, on or flash.") end
    return word
end

-- Where the sequence is after a playback command.
local function playState(ctx, seq)
    ctx:pause(0.1)
    local out = sequenceHead(seq)
    local playing, k, name = Seq.playing(ctx, seq)
    out.is_playing = playing
    if playing and k then out.current_cue, out.current_cue_name = cueText(k), name end
    return out
end

operation("play.goto", "full", "playback", function(ctx, a)
    local seq, k = Seq.resolve(ctx, a.sequence), cueNumber(a.cue)
    Cue.need(seq, k)
    ctx.summary = "Goto " .. Cue.address(seq, k)
    ctx:cmd("Goto " .. Cue.address(seq, k), true)
    return playState(ctx, seq)
end)

operation("play.action", "full", "playback", function(ctx, a)
    local word = actionWord(a.action)
    local seq = Seq.resolve(ctx, a.sequence)
    ctx.summary = word .. " Sequence " .. seq.no
    ctx:cmd(word .. " Sequence " .. seq.no, true)
    local out = playState(ctx, seq)
    out.action = a.action
    return out
end)

local function executorInUse(a)
    local address = executorAddress(a)
    local exec = Obj.at(address)
    local target = exec and assignedTo(exec)
    if not target then fail("not_found", address .. " is empty.") end
    return address, exec, target
end

operation("exec.go", "full", "playback", function(ctx, a)
    local word = actionWord(a.action)
    local address, exec, target = executorInUse(a)
    -- Always with the page: "Executor 201" alone means the page that happens to be open.
    ctx.summary = word .. " " .. address
    ctx:cmd(word .. " " .. address, true)
    ctx:pause(0.1)
    return { address = address, action = a.action, assigned = Obj.name(target), is_running = Seq.runs(exec) or Seq.runs(target) }
end)

operation("exec.fader", "full", "moving a fader", function(ctx, a)
    local value = percent(a.value, "The fader level")
    local address, exec, target = executorInUse(a)
    ctx.summary = "Fader of " .. address .. " to " .. plain(value)
    ctx.touched = true
    local ok, err = pcall(function() exec:SetFader({ value = value, token = "FaderMaster" }) end)
    if not ok then fail("ma3_error", "The fader of " .. address .. " could not be set: " .. tostring(err)) end
    ctx:pause(0.1)
    local okRead, level = pcall(function() return exec:GetFader({ token = "FaderMaster" }) end)
    level = okRead and tonumber(level) or nil
    if not level then
        ctx:warn("The fader level could not be read back.")
    elseif math.abs(level - value) > 1 then
        fail("not_applied", "The fader of " .. address .. " is at " .. plain(level) .. " instead of " .. plain(value) .. ".")
    end
    return { address = address, level = round(level), assigned = Obj.name(target) }
end)


-- ---- raw commands -----------------------------------------------------------

-- Tells what a command does when it only touches the selection and the programmer of this
-- user: "select", "value" or "clear". nil for everything else. This lists what is allowed;
-- a list of forbidden words cannot work, because the console accepts so many short forms.
local function ownProgrammerCommand(text)
    local s = trim(text)
    if s:find("[;$/" .. CONTROL .. "]") then return nil end
    local low = lower(s):gsub(" +", " ")
    if low == "clearall" then return "clearall" end
    if low == "clear" or low == "clearselection" or low == "clearactive" then return "clear" end
    local function level(v) return v == "full" or v == "zero" or (v:match("^%d+%.?%d*$") ~= nil and tonumber(v) <= 100) end
    local v = low:match("^at (.+)$")
    if v then return (level(v) or v:match("^preset %d+%.%d+$")) and "value" or nil end
    v = low:match('^attribute "[a-z0-9_ ]+" at (.+)$')
    if v then return level(v) and "value" or nil end
    -- "+ Fixture 5" adds to the selection.
    if low:find("^%+ *fixture ") or low:find("^%+ *group ") then
        s = s:gsub("^%+ *", "")
        low = lower(s)
    end
    local word = low:match("^([a-z]+)")
    if word ~= "fixture" and word ~= "group" then return nil end
    local selection, at = s:match("^(.-) +[Aa][Tt] +(.+)$")
    if at and not level(lower(at)) then return nil end
    if not pcall(Selection.parse, selection or s) then return nil end
    return at and "value" or "select"
end

-- Commands that can open a window at the console and wait there for an answer, unless they end
-- with /NoConfirmation. The console also takes them shortened; the number is the length from
-- which on a short form means this command.
local ASKS = {
    store = 1, delete = 1, copy = 2, import = 2, assign = 2, autocreate = 2, autostore = 5, cleanup = 5, clone = 3, cook = 3, copycrashlog = 5,
    exchange = 3, insert = 2, newshow = 3, oops = 1, paste = 3, reboot = 1, restart = 3, shutdown = 2,
}

-- The commands of a line in small letters, one by one.
local function commandsOf(text)
    local out, start, quoted = {}, 1, false
    for i = 1, #text + 1 do
        local c = text:sub(i, i)
        if c == '"' then quoted = not quoted end
        if c == "" or (c == ";" and not quoted) then out[#out + 1], start = lower(text:sub(start, i - 1)), i + 1 end
    end
    return out
end

-- Whether a word is this keyword. The console takes them shortened, but not shorter than so many letters.
local function isWord(word, name, short) return word ~= nil and #word >= short and name:sub(1, #word) == word end

-- Why this line would open such a window and what to do about it, or nil.
local function asks(text)
    for _, command in ipairs(commandsOf(text)) do
        local part = command:gsub('"[^"]*"', '""')
        local word, rest = part:match("^ *([a-z]+) *(.-) *$")
        -- MA3 takes /NoConfirmation for the new name here.
        if isWord(word, "saveshow", 2) and rest ~= "" then
            return "Use SaveShow with nothing behind it. With a new name, and also with /NC, MA3 opens a window at the console and waits for somebody to answer it."
        end
        local answered = false
        for option in part:gmatch("/ *([a-z]+)") do
            answered = answered or option == "nc" or ("noconfirmation"):sub(1, #option) == option
        end
        for name, short in pairs(ASKS) do
            if not answered and isWord(word, name, short) then
                return "Add /NC to the " .. name .. " command. Otherwise MA3 can open a window at the console and wait for somebody to answer it."
            end
        end
    end
    return nil
end

-- Copying a cue as a whole can stop all playback, see copyCue. Tells why this line must not be run because of
-- that, or nil. It looks at all cues of the sequences that are copied from: how a line names them is up to MA3.
local function copiesSplitCue(ctx, text)
    for _, command in ipairs(commandsOf(text)) do
        local word, rest = command:match("^ *([a-z]+)(.*)$")
        local source = (rest or ""):gsub(" at .*$", "")
        if isWord(word, "copy", 2) and source:find("%f[%a]cue?%f[%A]") and not source:find("%f[%a]part?%f[%A]") then
            local numbers = {}
            for no in source:gmatch("%f[%a]seq%a* *(%d+)") do numbers[#numbers + 1] = tonumber(no) end
            for _, no in ipairs(#numbers > 0 and numbers or { 0 }) do
                local seq = Seq.resolve(ctx, no)
                for _, c in ipairs(Seq.cues(seq)) do
                    local part = {} -- the one that has a channel
                    for _, p in ipairs(Cue.values(ctx, c.h)) do
                        for ui in pairs(p.rows) do
                            local channel = math.floor(ui)
                            if part[channel] and part[channel] ~= p.no then
                                return "Sequence " .. seq.no .. " cue " .. cueText(c.k) .. " has values for the same channels in several parts. When such a cue is copied as a whole, "
                                    .. "MA3 2.5.1 can stop playing any sequence until it is started again. Copy its parts one by one: Copy Sequence " .. seq.no .. " Cue " .. cueText(c.k)
                                    .. " Part " .. part[channel] .. " At ... Part " .. part[channel] .. " /NC."
                            end
                            part[channel] = p.no
                        end
                    end
                end
            end
        end
    end
    return nil
end

operation("cmd", "program", "the command", function(ctx, a)
    local text = trim(a.command or "")
    if text == "" then fail("bad_argument", "The command is empty.") end
    ctx.summary = "Command \"" .. text .. "\""
    local kind = ownProgrammerCommand(text)
    if kind == "clearall" then
        local out = clearLive(ctx)
        out.command, out.answer = text, "OK"
        return out
    end
    -- Values that a command took out of the programmer are not ours any more, see lostOnes.
    local function forget()
        local rows = Prog.scan(ctx).rows
        for ui in pairs(G.ours or {}) do if not rows[ui] then G.ours[ui] = nil end end
        return rows
    end
    if kind then
        needNormal()
        local lease = Prog.lease(ctx)
        if kind ~= "value" then
            ctx:cmd(text)
            if kind == "clear" then forget() end
            return { command = text, answer = "OK" }
        end
        -- The selection first, to see whose values are on these fixtures. Nobody knows beforehand which
        -- channels a preset sets.
        local before, selection, at = Prog.scan(ctx).rows, text:match("^(.-) +([Aa][Tt] +.+)$")
        if not selection or lower(selection):find("^attribute ") then at = text else ctx:cmd(selection) end
        local reach = channelsOn(ctx, Fixture.reach(ctx, setOf(Selection.list())))
        ctx:hold(function()
            local others = othersOn(ctx, reach, "fixtures")
            if others then
                fail("in_use", others .. ". " .. ONLY_ONE .. ", so this command could take theirs away for good. Nothing was set. "
                    .. "ma3_set_attribute only touches the attribute that you name.")
            end
            lease.dirty, ctx.touched = true, true
            ctx:cmd(at)
        end)
        ctx:pause()
        G.ours = G.ours or {}
        for ui, v in pairs(Prog.difference(forget(), before)) do
            if Prog.owner(ctx, ui, v) ~= "not ours" then G.ours[ui] = v end
        end
        ctx:warn(LIVE)
        return { command = text, answer = "OK" }
    end
    Mode.require("full", "\"" .. text .. "\"")
    -- Errors tell which command the person at the console can use. An agent must not run it itself.
    if lower(text):find("mcp_mode", 1, true) or lower(text):find("mcp_shared_profile", 1, true) or lower(text):find("mcp_setup", 1, true) then
        fail("locked", "What agents may do is up to the person at the console. Ask them. Nothing was run.")
    end
    local window = asks(text)
    if window then fail("bad_argument", window .. " Nothing was run.") end
    local split = copiesSplitCue(ctx, text)
    if split then fail("not_supported", split .. " Nothing was run.") end
    -- Nobody can tell which commands use the programmer, so this counts for all of them. The
    -- playback tools do not need it.
    Profile.check()
    ctx:cmd(text, true)
    ctx.cleaning = true -- it was run, so nothing may take the answer away
    ctx:pause()
    if Prog.environment() == "Normal" then forget() end
    ctx:warn("This was a raw command: it was not checked, backed up or written to the change log.")
    return { command = text, answer = "OK" }
end, function(a) return ownProgrammerCommand(tostring(a.command or "")) == "clearall" end)


-- ---- pictures of the 3D view -----------------------------------------------

-- One picture, or a film when there are "seconds" (for each cue).
--   cues: numbers in thousandths. None: what is on stage now
operation("view", "program", "pictures of the 3D view", function(ctx, a)
    local screen = integer(a.screen, "The screen", 1, 7, 1)
    local width = integer(a.width, "The width", 320, 1920, 1280)
    local seconds = tonumber(a.seconds)
    local cues, seq = {}, nil
    local out = { cues = Json.array({}), screen = screen }
    if type(a.cues) == "table" and #a.cues > 0 then
        seq = Seq.resolve(ctx, a.sequence)
        out.sequence, out.sequence_name = seq.no, seq.name
        for i, k in ipairs(a.cues) do
            k = cueNumber(k)
            local props = Cue.props(Cue.need(seq, k))
            cues[i] = { k = k, takes = Viewer.duration(props) }
            out.cues[i] = { cue = cueText(k), name = props.name, takes = round(cues[i].takes) }
        end
    end
    if seconds and (seconds <= 0 or seconds * math.max(1, #cues) > 60) then
        fail("bad_argument", "A film can be up to 60 seconds long, all cues together.")
    end
    ctx.summary = (seconds and "Filmed " or "Took a picture of ")
        .. (seq and "sequence " .. seq.no .. " cue " .. cueText(cues[1].k) .. (#cues > 1 and " to " .. cueText(cues[#cues].k) or "") .. " in Preview" or "the stage in 3D")

    if seq then
        Preview.needClean()
    elseif Prog.environment() ~= "Normal" then
        fail("in_preview", "This station is in Preview, and not because of me, so the 3D view does not show the stage. Leave it at the console (Preview Off), then try again.",
            { retry_safe = true })
    end

    local function start(i, t)
        ctx:cmd("Preview Sequence " .. seq.no .. " Cue " .. cueText(cues[i].k))
        if not Obj.is(Obj.get(seq.h, "PreviewCopy")) then fail("not_applied", "MA3 said OK, but it did not start cue " .. cueText(cues[i].k) .. " in Preview.") end
        out.cues[i].at = round(t)
    end
    local function shoot(v)
        v.id = ctx.id
        ctx.step = seconds and "filming the 3D view" or "taking the picture"
        if seconds then
            local nextCue = 1
            if seq then
                -- The 3D window follows a few frames later. Until then it would still show the stage.
                start(1, 0)
                nextCue = 2
                ctx:pause(0.15)
            end
            out.times = Viewer.film(ctx, v, seconds * math.max(1, #cues), width, function(t)
                if cues[nextCue] and t >= (nextCue - 1) * seconds then start(nextCue, t) nextCue = nextCue + 1 end
            end)
            return
        end
        if seq then
            start(1)
            if cues[1].takes > Viewer.LONGEST_FADE then
                ctx:warn("The cue takes " .. plain(cues[1].takes) .. " seconds. The picture was taken after " .. Viewer.LONGEST_FADE .. ", so it is not complete there.")
            end
            ctx:pause(math.min(cues[1].takes, Viewer.LONGEST_FADE) + 0.6)
        end
        Viewer.picture(ctx, v, width)
    end

    Viewer.run(ctx, screen, trim(a.camera or "front"), function(v)
        if seq then
            Preview.run(ctx, ctx.summary, function()
                local ok, err = pcall(shoot, v)
                -- Takes the sequence out of Preview again. When somebody left Preview, there is nothing to do.
                if Preview.active() then
                    ctx.cleaning = true
                    pcall(ctx.cmd, ctx, "Preview Off Sequence " .. seq.no)
                    ctx.cleaning = false
                end
                if not ok then error(err, 0) end
            end)
        else
            shoot(v)
        end
        out.camera, out.pictures = v.angle, v.pictures
    end)
    out.shows = seq and "the cues in Preview, alone and without anything else that is running" or "the stage as it is now"
    return out
end)


-- ---- groups and presets -------------------------------------------------------

-- begin groups
-- Groups and presets are kept in pools. A change is written to the log as the object before and after it:
--   { kind = "pool", what = "group" or "preset", ref = "5" or "4.12", before = record, after = record,
--     backup = ref, moved = ref }
-- backup: a copy of the old content, in a high free slot of the same pool. moved: nothing is ever deleted
-- for good. It goes to such a slot, because what follows an object (cues, recipes, executors) goes along
-- when it is moved, and comes back with it. Measured on onPC 2.5.1: a cue loses its links when a preset is
-- deleted, a recipe loses its values as well, and neither comes back with a copy in the same place.
do (function() -- a function of its own, because Lua allows only 200 local variables in one
    local BACKUP, FIRST, LAST = Backup.OBJECT, Backup.FIRST, Backup.LAST
    local TITLE = { group = "Group", preset = "Preset" }

    local function address(what, ref) return TITLE[what] .. " " .. ref end

    -- The pools, looked up once: in Preview the console can work with another data pool.
    local function poolsOf(ctx)
        if not ctx.pools then
            local ok, groups = pcall(function() return DataPool().Groups end)
            if not ok or not groups then fail("unreadable", "The groups cannot be read.") end
            ctx.pools = { group = groups }
            for _, p in ipairs(Preset.pools()) do if Obj.no(p) then ctx.pools[math.floor(Obj.no(p))] = p end end
        end
        return ctx.pools
    end

    -- The pool of an object and its number in there: "4.12" is number 12 in pool 4.
    local function placeOf(ctx, what, ref)
        if what == "group" then return poolsOf(ctx).group, tonumber(ref) end
        local pool, no = ref:match("^(%d+)%.(%d+)$")
        return poolsOf(ctx)[tonumber(pool)], tonumber(no)
    end

    local function child(pool, no)
        for _, h in ipairs(Obj.children(pool)) do if Obj.no(h) == no then return h end end
        return nil
    end

    local function find(ctx, what, ref)
        local pool, no = placeOf(ctx, what, ref)
        return pool and child(pool, no) or nil
    end

    local function kindOf(v)
        if TITLE[v] then return v end
        fail("bad_argument", "The kind must be \"group\" or \"preset\".")
    end

    -- What an agent wrote for a group or a preset, as { what, ref, h, address }. A number may be free, a name has
    -- to exist.
    local function resolve(ctx, what, text, new)
        local s = trim(text or ""):gsub("^" .. (what == "group" and "[Gg]roup" or "[Pp]reset") .. " +", "")
        local ref
        if what == "preset" then
            local pool, no = s:match("^(%d+)%.(%d+)$")
            if pool then
                if not poolsOf(ctx)[tonumber(pool)] then fail("not_found", "There is no preset pool " .. pool .. ".") end
                ref = tonumber(pool) .. "." .. integer(no, "The number of the preset", 1, LAST)
            else
                ref = Preset.resolve(s).ref
            end
        elseif s:match("^%d+$") then
            ref = tostring(integer(s, "The number of the group", 1, LAST))
        else
            local found, name = {}, lower(s:match('^"(.*)"$') or s)
            for _, h in ipairs(name ~= "" and Obj.children(poolsOf(ctx).group) or {}) do
                if lower(Obj.name(h) or "") == name then found[#found + 1] = tostring(Obj.no(h)) end
            end
            if #found == 0 then fail("not_found", "There is no group \"" .. s .. "\". ma3_list_groups shows what exists. Give a new one a number.") end
            if #found > 1 then fail("ambiguous", "Several groups are called \"" .. s .. "\": " .. table.concat(found, ", ") .. ". Use the number.") end
            ref = found[1]
        end
        local item = { what = what, ref = ref, h = find(ctx, what, ref), address = address(what, ref) }
        if not item.h and not new then fail("not_found", item.address .. " does not exist.") end
        return item
    end

    -- Stops for what nobody may change through here.
    local function changeable(item)
        if not item.h then return end
        if Backup.object(item.h) then
            fail("backup", item.address .. " is a backup from this server, and an undo may need it. It can be copied, or deleted at the console.")
        elseif Obj.locked(item.h) then
            fail("locked_object", item.address .. " is locked in the show (its setting Lock), so MA3 does not let anybody change it. Nothing was changed.")
        end
    end

    -- The name that somebody gave to it, "" for the one that MA3 makes: "Group 5", or "[Red]" for a preset with
    -- links to others.
    local function givenName(h)
        local name = Obj.name(h) or ""
        if name:match("^%[.*%]$") or name == tostring(Obj.class(h)) .. " " .. tostring(Obj.no(h)) then return "" end
        return name
    end

    local function appearanceOf(h)
        local a = Obj.field(h, "Appearance")
        if not Obj.is(a) then a = Obj.get(h, "Appearance") end
        return Obj.is(a) and Obj.no(a) and math.floor(Obj.no(a)) or nil
    end

    -- ---- what is in them ----

    -- The fixtures of a group: { [patch index] = "x,y,z" }. The order is the place in the grid. The list
    -- that the console hands out is sorted by the patch and says nothing about it.
    local function gridOf(ctx, h)
        local data, out = Obj.get(h, "SelectionData"), {}
        if data ~= nil and type(data) ~= "table" then fail("unreadable", "The console does not tell which fixtures are in " .. tostring(Obj.name(h)) .. ".") end
        for _, d in ipairs(data or {}) do
            local g = type(d.grid) == "table" and d.grid or {}
            out[math.floor(d.sf_index)] = string.format("%d,%d,%d", g.x or 0, g.y or 0, g.z or 0)
            ctx:work(1)
        end
        return out
    end

    local function selectedGrid()
        local out, ok, sf, x, y, z = {}, pcall(function() return SelectionFirst() end)
        while ok and sf ~= nil and not out[sf] do
            out[sf] = string.format("%d,%d,%d", x or 0, y or 0, z or 0)
            ok, sf, x, y, z = pcall(function() return SelectionNext(sf) end)
        end
        return out
    end

    local function inOrder(grid)
        local list = {}
        for sf, at in pairs(grid) do
            local x, y, z = at:match("^(%-?%d+),(%-?%d+),(%-?%d+)$")
            list[#list + 1] = { sf = sf, x = tonumber(x), y = tonumber(y), z = tonumber(z) }
        end
        table.sort(list, function(a, b)
            if a.z ~= b.z then return a.z < b.z elseif a.y ~= b.y then return a.y < b.y elseif a.x ~= b.x then return a.x < b.x end
            return a.sf < b.sf
        end)
        return list
    end

    -- "44 + 41 Thru 43 + 10 Thru 1": the fixtures one after the other, as a selection that gives the same order.
    local function orderText(ctx, grid)
        local out, run = {}, {}
        local function close()
            if #run > 2 then out[#out + 1] = run[1] .. " Thru " .. run[#run]
            else for _, n in ipairs(run) do out[#out + 1] = tostring(n) end end
            run = {}
        end
        for _, f in ipairs(inOrder(grid)) do
            local label = Fixture.label(Fixture.info(ctx, f.sf))
            local step = #run > 0 and type(label) == "number" and label - run[#run]
            if #run > 0 and not (step and math.abs(step) == 1 and (#run == 1 or step == run[2] - run[1])) then close() end
            if type(label) == "number" then run[#run + 1] = math.floor(label) else out[#out + 1] = tostring(label) end
            ctx:work(1)
        end
        close()
        return table.concat(out, " + ")
    end

    -- The values of a preset, as a table of values, and for whom each of them is:
    -- 1 for its own fixture, 2 for all of the same type, 3 for all.
    local function valuesIn(ctx, h)
        local ok, data = pcall(function() return GetPresetData(h, false, false) end)
        local rows, scope = {}, {}
        for key, d in pairs(ok and type(data) == "table" and data or {}) do
            if type(key) == "number" and type(d) == "table" then
                local ui = tonumber(d.ui_channel_index) or key
                Value.read(rows, ui, d)
                scope[math.floor(ui)] = tonumber(d.pm) or 1
                ctx:work(1)
            end
        end
        if next(rows) == nil and (not ok or type(data) ~= "table" or (Obj.text(h, "StoredData") or "") ~= "") then
            fail("unreadable", "The console does not hand out the values of preset " .. tostring(Preset.ref(h)) .. ".")
        end
        return rows, scope
    end

    -- A fingerprint of the content. The name and the appearance are not in it.
    local function contentPrint(ctx, what, h)
        local hash = Hash.new()
        if what == "group" then
            local grid = gridOf(ctx, h)
            for _, sf in ipairs(sortedKeys(grid)) do Hash.add(hash, sf .. " " .. grid[sf] .. "\n") end
        else
            local rows, scope = valuesIn(ctx, h)
            for _, ui in ipairs(sortedKeys(rows)) do
                Hash.add(hash, ui .. " " .. scope[math.floor(ui)] .. " " .. Value.canon(rows[ui]) .. "\n")
                ctx:work(1)
            end
            for _, line in ipairs(Obj.children(h)) do Hash.add(hash, "recipe " .. tostring(Obj.name(line)) .. "\n") end
        end
        return Hash.text(hash)
    end

    -- What the change log keeps of an object.
    local function record(ctx, what, h)
        if not h then return nil end
        local n
        if what == "group" then n = countKeys(gridOf(ctx, h)) else n = countKeys((valuesIn(ctx, h))) end
        return { name = givenName(h), appearance = appearanceOf(h) or 0, note = Obj.text(h, "Note") or "", print = contentPrint(ctx, what, h), count = n }
    end

    local function sizeOf(what, rec) return rec.count .. (what == "group" and " fixture" or " value") .. (rec.count == 1 and "" or "s") end

    -- For an answer: { group = 5 } or { preset = "4.12" }, with other fields.
    local function named(item, out)
        out[item.what] = item.what == "group" and math.floor(tonumber(item.ref)) or item.ref
        return out
    end

    local function shownAs(ctx, item, h)
        local out = named(item, { name = Obj.name(h) })
        if item.what == "group" then
            local grid = gridOf(ctx, h)
            out.in_order, out.fixture_count = orderText(ctx, grid), countKeys(grid)
        else
            local rows, scope = valuesIn(ctx, h)
            out.values, out.scope = countKeys(rows), Obj.text(h, "PresetMode")
            out.rows = rowsOut(ctx, rows)
            -- MA3 keeps a value that is for many in the channel of one fixture.
            local n, texts = { 0, 0, 0 }, {}
            for ui in pairs(rows) do n[scope[math.floor(ui)]] = (n[scope[math.floor(ui)]] or 0) + 1 end
            for i, text in ipairs({ "only for the fixture itself", "for all fixtures of its type", "for all fixtures" }) do
                if n[i] > 0 then texts[#texts + 1] = n[i] .. " " .. text end
            end
            if n[2] + n[3] > 0 then out.values_are = table.concat(texts, ", ") end
        end
        local a = Obj.field(h, "Appearance")
        out.appearance = Obj.is(a) and Obj.name(a) or nil
        return out
    end

    -- ---- who uses them ----

    -- Everything that follows an object:
    --   links:   addresses of the preset and of the presets with links to it, as a set
    --   cues:    { { seq, k, part, recipe } }
    --   others:  other places, as texts
    local function usersOf(ctx, item)
        local use, seen, seqs = { links = {}, cues = {}, others = Json.array({}) }, {}, {}
        local function cueOf(part, recipe)
            local cue = Obj.parent(part)
            local seq = cue and Obj.parent(cue)
            if not seq or not Obj.no(cue) then return end
            local no = Obj.no(seq)
            seqs[no] = seqs[no] or { no = no, h = seq, name = Obj.name(seq) }
            use.cues[#use.cues + 1] = { seq = seqs[no], k = math.floor(Obj.no(cue) + 0.5), part = tonumber(Obj.get(part, "Part")) or 0,
                recipe = recipe, h = part }
        end
        local function follow(h)
            local at = Obj.addr(h)
            if not at or seen[at] then return end
            seen[at] = true
            if Obj.class(h) == "Preset" then use.links[at] = true end
            local ok, list = pcall(function() return h:GetReferences() end)
            if not ok or type(list) ~= "table" then
                fail("unreadable", "The console does not tell what uses " .. item.address .. ", so nothing was changed.")
            end
            for _, x in ipairs(list) do
                local class, above = Obj.class(x) or "?", Obj.parent(x)
                if class == "Part" then
                    cueOf(x)
                elseif class:find("Recipe$") then
                    if above and Obj.class(above) == "Preset" then
                        use.others[#use.others + 1] = "a recipe in preset " .. tostring(Preset.ref(above))
                        follow(above)
                    elseif above then
                        cueOf(above, true)
                    end
                elseif class == "Preset" then
                    use.others[#use.others + 1] = "preset " .. tostring(Preset.ref(x))
                    follow(x)
                elseif class == "Executor" then
                    use.others[#use.others + 1] = "executor " .. tostring(above and Obj.no(above)) .. "." .. tostring(Obj.no(x))
                else
                    use.others[#use.others + 1] = class .. " " .. tostring(Obj.name(x) or Obj.addr(x))
                end
                ctx:work(5)
            end
        end
        if item.h then follow(item.h) end
        return use
    end

    -- For an answer: { { sequence, sequence_name, in_cues = "1, 2.5", by_recipe }, ... } and the other places. The
    -- backups are not among them, see tellBackups.
    local function usedIn(use)
        local out, bySeq = Json.array({}), {}
        for _, c in ipairs(use.cues) do
            if not Backup.named(c.seq.name) then
                local s = bySeq[c.seq.no]
                if not s then
                    s = { r = { sequence = c.seq.no, sequence_name = c.seq.name }, ks = {} }
                    bySeq[c.seq.no], out[#out + 1] = s, s.r
                end
                s.ks[c.k] = true
                s.r.by_recipe = s.r.by_recipe or c.recipe
            end
        end
        for _, s in pairs(bySeq) do
            local names = {}
            for _, k in ipairs(sortedKeys(s.ks)) do names[#names + 1] = cueText(k) end
            s.r.in_cues = table.concat(names, ", ")
        end
        table.sort(out, function(a, b) return a.sequence < b.sequence end)
        for _, text in ipairs(use.others) do out[#out + 1] = { other = text } end
        return #out > 0 and out or nil
    end

    local function usedText(list)
        local out = {}
        for i, u in ipairs(list or {}) do
            if i > 6 then out[#out + 1] = "and " .. #list - 6 .. " more" break end
            out[i] = u.other or ("cue " .. u.in_cues .. " of sequence " .. u.sequence .. (u.by_recipe and " (recipe)" or ""))
        end
        return table.concat(out, "; ")
    end

    -- A backup follows an object to another place like any other cue, and its recipes are cooked again when the content changes.
    -- It is not the same as in the change log then, until this is undone.
    --   moved: whether the object goes to another place
    local function tellBackups(ctx, item, use, moved)
        local seqs = {}
        for _, c in ipairs(use.cues) do if (moved or c.recipe) and Backup.named(c.seq.name) then seqs[c.seq.no] = true end end
        if next(seqs) == nil then return end
        ctx:warn("Backups of older changes use " .. item.address .. " (sequence " .. table.concat(sortedKeys(seqs), ", ")
            .. "). Those changes can only be undone after this one was undone.")
    end

    -- The sequences that these cues are in, with those that share them.
    --   use.group: { [number of a sequence] = the same number for all that share their cues }
    local function sequencesOf(ctx, use)
        if not use.seqs then
            use.seqs, use.group = {}, {}
            for _, c in ipairs(use.cues) do
                for _, s in ipairs(use.group[c.seq.no] and {} or Seq.sharing(ctx, c.seq)) do
                    if not use.group[s.no] then use.seqs[#use.seqs + 1], use.group[s.no] = s, c.seq.no end
                end
            end
        end
        return use.seqs
    end

    local function position(ctx, use)
        local out = {}
        for i, s in ipairs(sequencesOf(ctx, use)) do out[i] = Seq.position(s) end
        return table.concat(out, ",")
    end

    -- Whether something that is on stage now follows this object, as a sentence, or nil.
    --   programmers: also look at the values in the programmers. Not from inside Preview
    local function onStage(ctx, item, use, programmers)
        if item.what == "group" and item.h then
            local mode = Obj.text(item.h, "Mode") or ""
            if mode ~= "" and lower(mode) ~= "none" then return item.address .. " is a group master (mode " .. mode .. ")" end
        end
        for _, s in ipairs(sequencesOf(ctx, use)) do
            local playing, current = Seq.playing(ctx, s, true)
            if playing then
                local head = "Sequence " .. s.no .. " is running"
                if not current then return head .. ", and its current cue cannot be read" end
                head = head .. " in cue " .. cueText(current)
                -- A recipe also counts when nothing of it is visible now: it is cooked again, and fixtures and attributes that
                -- are new in it track into the current cue.
                for _, c in ipairs(use.cues) do
                    if c.recipe and use.group[c.seq.no] == use.group[s.no] and (c.k <= current or not Seq.releasesFirst(s)) then
                        return head .. ", and a recipe in cue " .. cueText(c.k) .. " uses " .. item.address
                    end
                end
                for _, e in pairs(Book.look(ctx, Book.open(ctx, s), current, nil, { round = true })) do
                    for at in pairs(Value.presets(e.v)) do
                        if use.links[at] then return head .. ", where values from " .. item.address .. " are on stage" end
                    end
                    ctx:work(1)
                end
            end
        end
        if programmers and next(use.links) ~= nil then
            for ui, v in pairs(Prog.scan(ctx).rows) do
                for at in pairs(Value.presets(v)) do
                    if use.links[at] then
                        local owner, user = Prog.owner(ctx, ui, v)
                        return "The programmer of " .. (owner == "not ours" and user or "a user") .. " holds values from " .. item.address
                    end
                end
            end
        end
        return nil
    end

    -- Sends a command that changes the content of an object. In the same frame it looks whether the object is still
    -- what this request knows, and whether something went on stage that follows it.
    --   before: record of what is there, nil for a free place
    local function send(ctx, item, use, before, allowLive, command)
        for _ = 1, 5 do
            local at = position(ctx, use)
            if not allowLive then Stage.stopIfLive(onStage(ctx, item, use)) end
            local sent = ctx:hold(function()
                local h = find(ctx, item.what, item.ref)
                if (h ~= nil) ~= (before ~= nil) or (h and contentPrint(ctx, item.what, h) ~= before.print) then
                    fail("changed", "Somebody changed " .. item.address .. " just now, while I was preparing this. It was not touched. Look at it first.",
                        { retry_safe = true })
                end
                if not allowLive and position(ctx, use) ~= at then return false end
                ctx:cmd(command, true)
                return true
            end)
            if sent then return end
        end
        fail("changed", "The sequences that use " .. item.address .. " went on every time I looked, so nothing was changed. "
            .. "Try again when they stay in a cue.", { retry_safe = true })
    end

    -- ---- names and appearances ----

    -- MA3 adds #2 to a name that another object in the pool has.
    local function sameName(now, wanted)
        return now == wanted or (wanted ~= "" and now:sub(1, #wanted) == wanted and now:sub(#wanted + 1):match("^#%d+$") ~= nil)
    end

    -- Gives an object its name, appearance and note, and reads them back.   want: { name, appearance, note }, nil for as it is
    local function decorate(ctx, item, want)
        local h = find(ctx, item.what, item.ref)
        if want.name and not sameName(givenName(h), want.name) then
            if want.name:find('["$]') then fail("bad_argument", "Quotes and $ are not possible in a name.") end
            ctx:cmd("Set " .. item.address .. ' Property "Name" "' .. want.name .. '"', true)
            if not ctx:waitFor(0.5, function() return sameName(givenName(h), want.name) end) then
                fail("not_applied", "MA3 said OK, but " .. item.address .. " is called \"" .. tostring(Obj.name(h)) .. "\" and not \"" .. want.name .. "\".")
            end
            if givenName(h) ~= want.name and want.name:sub(1, #BACKUP) ~= BACKUP then
                ctx:warn("Another one in this pool is called \"" .. want.name .. "\", so MA3 made it \"" .. givenName(h) .. "\".")
            end
        end
        if want.appearance and (appearanceOf(h) or 0) ~= want.appearance then
            ctx:cmd("Set " .. item.address .. ' Property "Appearance" "' .. (want.appearance > 0 and want.appearance or "") .. '"', true)
            if not ctx:waitFor(0.5, function() return (appearanceOf(h) or 0) == want.appearance end) then
                fail("not_applied", "MA3 said OK, but the appearance of " .. item.address .. " did not change.")
            end
        end
        if want.note and (Obj.text(h, "Note") or "") ~= want.note then
            if want.note:find('["$%c]') then
                ctx:warn("The note of " .. item.address .. " could not be put back, because a command cannot hold it: " .. want.note)
            else
                Thing.set(ctx, item.address, h, "Note", want.note)
            end
        end
    end

    local function appearances()
        local ok, pool = pcall(function() return ShowData().Appearances end)
        if not ok or not pool then fail("unreadable", "The appearances cannot be read.") end
        return pool
    end

    -- What an agent wrote for a color: { no, name } of the appearance, or { rgb = "FF8000" } when it has to be made.
    -- MA3 has no color for a pool object, only appearances. "none" takes it away.
    local function appearanceFor(text)
        if text == nil then return nil end
        local s = trim(text)
        if lower(s) == "none" then return { no = 0, name = "none" } end
        local rgb = s:match("^#(%x%x%x%x%x%x)$")
        rgb = rgb and rgb:upper()
        local name = rgb and "MCP #" .. rgb or s
        for _, h in ipairs(Obj.children(appearances())) do
            local same = lower(Obj.name(h) or "") == lower(name) and (not rgb or lower(Obj.text(h, "BackRGBA") or "") == lower(rgb) .. "ff")
            if same or (not rgb and s == tostring(Obj.no(h))) then return { no = math.floor(Obj.no(h)), name = Obj.name(h) } end
        end
        if rgb then return { rgb = rgb, name = name } end
        fail("not_found", "There is no appearance \"" .. s .. "\". Use a color like \"#FF8000\", the number or name of an appearance, or \"none\".")
    end

    local function makeAppearance(ctx, a)
        if a.no then return a.no end
        local pool, no = appearances(), nil
        for n = FIRST, LAST do if not child(pool, n) then no = n break end end
        if not no then fail("no_place", "There is no free appearance from " .. FIRST .. " to " .. LAST .. ".") end
        ctx:cmd("Store Appearance " .. no .. " /NoConfirmation", true)
        ctx:cmd("Set Appearance " .. no .. ' Property "Name" "' .. a.name .. '"', true)
        ctx:cmd("Set Appearance " .. no .. ' Property "BackRGBA" "' .. a.rgb .. 'FF"', true)
        local h
        if not ctx:waitFor(0.5, function()
            h = child(pool, no)
            return h ~= nil and lower(Obj.text(h, "BackRGBA") or "") == lower(a.rgb) .. "ff" and Obj.name(h) == a.name
        end) then
            fail("not_applied", "MA3 said OK, but it did not make appearance " .. no .. " with the color #" .. a.rgb .. ".")
        end
        return no
    end

    -- ---- backups ----

    -- A free slot for backups in the pool of this object.
    local function freeSlot(ctx, item)
        local pool = placeOf(ctx, item.what, item.ref)
        local taken = {}
        for _, h in ipairs(Obj.children(pool)) do taken[Obj.no(h) or 0] = true end
        for n = FIRST, LAST do
            if not taken[n] then return (item.what == "preset" and item.ref:match("^%d+") .. "." or "") .. n end
        end
        fail("backup_failed", "There is no free place for a backup of " .. item.address .. " (" .. FIRST .. " to " .. LAST .. " in the same pool). "
            .. "Nothing was changed. The operator can delete old ones that are called \"" .. BACKUP .. "\".")
    end

    local function backupName(item, before)
        return trim(BACKUP .. " " .. item.ref:gsub("%.", "-") .. " " .. (before.name:gsub('["$]', "")))
    end

    -- Copies an object to its backup slot and compares the copy.
    local function copyAway(ctx, item, before, slot)
        local copy = { what = item.what, ref = slot, address = address(item.what, slot) }
        ctx:cmd("Copy " .. item.address .. " At " .. copy.address .. " /NoConfirmation")
        local h
        if not ctx:waitFor(0.5, function()
            h = find(ctx, item.what, slot)
            return h ~= nil and contentPrint(ctx, item.what, h) == before.print
        end) then
            fail("backup_failed", "The backup of " .. item.address .. " is not the same as the original. " .. item.address .. " itself was not changed.")
        end
        decorate(ctx, copy, { name = backupName(item, before) })
    end

    -- Moves an object to another place, and everything that uses it goes along.
    local function move(ctx, item, slot, before)
        local to = address(item.what, slot)
        ctx:hold(function()
            local h = find(ctx, item.what, item.ref)
            if not h or contentPrint(ctx, item.what, h) ~= before.print then
                fail("changed", "Somebody changed " .. item.address .. " just now, while I was preparing this. It was not touched.", { retry_safe = true })
            elseif find(ctx, item.what, slot) then
                -- MA3 would push what is there to the next place.
                fail("changed", to .. " is not free any more. Nothing was changed.", { retry_safe = true })
            end
            ctx:cmd("Move " .. item.address .. " At " .. to .. " /NoConfirmation", true)
        end)
        if not ctx:waitFor(0.5, function()
            local h = find(ctx, item.what, slot)
            return h ~= nil and not find(ctx, item.what, item.ref) and contentPrint(ctx, item.what, h) == before.print
        end) then
            fail("not_applied", "MA3 said OK, but it did not move " .. item.address .. " to " .. to .. ". Look at both of them.")
        end
    end

    -- ---- changes ----

    -- The fixture type of a channel, together with the cell.
    local function typeOf(ctx, ui)
        local sf = Channel.info(ctx, ui).sf
        local f = Fixture.info(ctx, sf)
        local main = sf
        for _, above in ipairs(f.fid and {} or f.above) do main = above if Fixture.info(ctx, above).fid then break end end
        local ok, t = pcall(function() return Obj.get(GetSubfixture(main), "FixtureType") end)
        return (ok and Obj.is(t) and Obj.addr(t) or tostring(ok and t or "?")) .. " " .. tostring(f.cell)
    end

    -- What a preset gives to a channel: its own value, that for its fixture type, or that for all.
    local function giver(ctx, rows, scope)
        local byType, forAll = {}, {}
        for ui, v in pairs(rows) do
            local key, s = Channel.info(ctx, ui).attribute .. " " .. ui % 1, scope[math.floor(ui)]
            if s == 2 then byType[key .. " " .. typeOf(ctx, ui)] = v elseif s == 3 then forAll[key] = v end
        end
        return function(ui)
            local key = Channel.info(ctx, ui).attribute .. " " .. ui % 1
            return rows[ui] or byType[key .. " " .. typeOf(ctx, ui)] or forAll[key]
        end
    end

    -- MA3 brings new values into the cues up to 0.2 seconds after the preset has them. Who reads a cue before that gets
    -- the old ones. So this waits for the first and the last cue, and a moment when recipes are worked out again.
    local function letFollow(ctx, item, use)
        local cues, recipes = {}, false
        for _, c in ipairs(use.cues) do
            if c.recipe then recipes = true elseif item.what == "preset" then cues[#cues + 1] = c end
        end
        if recipes then ctx:pause(0.3) end
        if #cues == 0 then return end
        local h = find(ctx, item.what, item.ref)
        local gives, link = giver(ctx, valuesIn(ctx, h)), Obj.addr(h)
        for _, c in ipairs({ cues[1], cues[#cues] }) do
            if not ctx:waitFor(1, function()
                for ui, v in pairs((valuesIn(ctx, c.h))) do
                    -- What the preset does not hold any more stays in the cue as it was.
                    local new = v.link == link and gives(ui)
                    if new and not Value.looksSame(new, v) then return false end
                end
                return true
            end) then
                ctx:warn("Cue " .. cueText(c.k) .. " of sequence " .. c.seq.no .. " does not show all of the values of " .. item.address
                    .. ". A cue that was linked to a Selective preset does not follow when that is Global or Universal. Read the cues that use it.")
                return
            end
        end
    end

    -- Why the cues would not follow a preset any more, or nil. A cue that was linked to a selective value waits for a value
    -- of just that fixture. It keeps the old one when the preset then has one for all fixtures or for all of a type.
    --   shared: whether a channel would get such a value
    local function scopeProblem(item, use, was, scope, shared)
        local linked
        for _, c in ipairs(use.cues) do linked = linked or not c.recipe end
        for ui in pairs(linked and was or {}) do
            if scope[math.floor(ui)] == 1 and shared(ui) then
                return item.address .. " has values for single fixtures, and cues that are linked to such values do not follow in MA3 when they "
                    .. "become Global or Universal. Nothing was changed. "
            end
        end
        return nil
    end

    -- Makes a change of an object, with a line in the log that can be undone.
    --   entry: summary, backup and moved. What the object is before and after it is added here
    --   use: what follows it, when its content changes
    local function change(ctx, item, before, entry, run, use)
        entry.kind, entry.what, entry.ref, entry.before = "pool", item.what, item.ref, before
        local _, id = Thing.change(ctx, entry, function()
            local ok, err = pcall(function()
                run()
                if before and use then letFollow(ctx, item, use) end
            end)
            ctx.cleaning = not ok or nil -- after an error only the log is missing
            local okAfter, after = pcall(function() return record(ctx, item.what, find(ctx, item.what, item.ref)) end)
            if okAfter then entry.after, entry.gone = after, after == nil or nil else entry.unknown = true end
            if not ok then error(err, 0) end
        end)
        return id
    end

    -- Why something that exists is not overwritten, or nil.
    local function occupied(item, before, a)
        if not before or a.override then return nil end
        return item.address .. " exists already: \"" .. tostring(Obj.name(item.h)) .. "\" with " .. sizeOf(item.what, before)
            .. ". Nothing was changed. Choose a free number, or pass override=True to change it."
    end

    -- What every tool that changes the content of a place checks first. In a dry run it only tells.
    local function openPlace(ctx, item, a)
        changeable(item)
        local before, use = record(ctx, item.what, item.h), usersOf(ctx, item)
        local problem = occupied(item, before, a)
        if problem and not a.dry_run then fail("occupied", problem) end
        if before then tellBackups(ctx, item, use) end
        local effect = before and onStage(ctx, item, use, true) or nil
        if not a.dry_run then Stage.permit(ctx, effect, a.allow_live) end
        return before, use, problem, effect
    end

    local MODES = { merge = "/Merge", overwrite = "/Overwrite", remove = "/Remove" }

    local function modeOf(item, mode)
        mode = mode or "merge"
        if not MODES[mode] then fail("bad_argument", "The mode must be merge, overwrite or remove.") end
        if mode == "remove" and not item.h then fail("not_found", item.address .. " does not exist, so nothing can be removed from it.") end
        return mode
    end

    local function actionOf(before, mode) return before and mode or "create" end

    -- What a group should hold after a store: a function that compares the grid that it has then.
    -- With merge MA3 puts new ones at the end, and also those that were in it already.
    local function groupCheck(was, chosen, mode)
        local want = {}
        for sf, at in pairs(mode == "overwrite" and {} or was) do want[sf] = at end
        for sf, at in pairs(chosen) do
            if mode == "remove" then want[sf] = nil elseif mode == "merge" and next(was) ~= nil then want[sf] = true else want[sf] = at end
        end
        return want, function(grid)
            for sf, at in pairs(want) do if grid[sf] == nil or (at ~= true and grid[sf] ~= at) then return false end end
            return countKeys(grid) == countKeys(want)
        end
    end

    operation("group.store", "program", "storing the group", function(ctx, a)
        local item = resolve(ctx, "group", a.group, true)
        local mode, name = modeOf(item, a.mode), cleanName(a.name)
        local terms = Selection.parse(a.fixtures)
        Selection.verify(terms)
        Preview.needClean()
        local before, use, problem, effect = openPlace(ctx, item, a)
        local was = item.h and gridOf(ctx, item.h) or {}
        ctx.summary = (before and "Changed " or "Stored ") .. item.address

        local chosen, want, right
        local function choose()
            Selection.apply(ctx, terms)
            chosen = selectedGrid()
            if next(chosen) == nil then fail("not_found", "\"" .. tostring(a.fixtures) .. "\" selects no fixtures.") end
            want, right = groupCheck(was, chosen, before and mode or "overwrite")
            if next(want) == nil then fail("bad_argument", item.address .. " would be empty. To delete it use ma3_delete_object.") end
            if mode == "remove" and countKeys(want) == countKeys(was) then fail("nothing_applied", "None of these fixtures are in " .. item.address .. ".") end
        end
        Preview.run(ctx, "testing a selection", choose) -- so that nothing is left behind when it cannot work
        if a.dry_run then
            return named(item, { action = "would " .. actionOf(before, mode), selected = orderText(ctx, chosen), fixture_count = countKeys(want),
                holds_now = item.h and orderText(ctx, was) or nil, used_in = usedIn(use), would_stop = problem, live_effect = effect, dry_run = true })
        end
        local entry = { summary = ctx.summary .. (name and " \"" .. name .. "\"" or "") .. " (" .. actionOf(before, mode) .. " " .. tostring(a.fixtures) .. ")",
            backup = before and freeSlot(ctx, item) or nil }
        local id = change(ctx, item, before, entry, function()
            if before then copyAway(ctx, item, before, entry.backup) end
            Preview.run(ctx, "storing " .. item.address, function()
                choose()
                send(ctx, item, use, before, a.allow_live, "Store " .. item.address .. (before and " " .. MODES[mode] or "")
                    .. (before and mode == "merge" and ' /GridMergeMode "Append X"' or "") .. " /NoConfirmation")
                local h
                if not ctx:waitFor(0.5, function()
                    h = find(ctx, "group", item.ref)
                    return h ~= nil and right(gridOf(ctx, h))
                end) then
                    fail("not_applied", "MA3 said OK, but " .. item.address .. (h and " holds " .. orderText(ctx, gridOf(ctx, h)) or " does not exist") .. ".")
                end
            end, function() return item.address .. " was stored." end)
            if name then decorate(ctx, item, { name = name }) end
        end, use)
        local out = shownAs(ctx, item, find(ctx, "group", item.ref))
        out.action, out.used_in, out.backup, out.change_id = actionOf(before, mode), usedIn(use), entry.backup, id
        return out
    end)

    -- ---- presets ----

    local SCOPES = { selective = 1, global = 2, universal = 3 }

    -- The feature group of the attribute of a channel. Preset pools 1 to 9 only take their own one.
    local function featureOf(ui)
        local ok, no = pcall(function() return Obj.no(Obj.parent(Obj.field(GetAttributeByUIChannel(math.floor(ui)), "Feature"))) end)
        return ok and no or nil
    end

    local function looksOf(a)
        local out = {}
        if type(a.looks) ~= "table" or #a.looks == 0 then fail("bad_argument", "No looks were given: which fixtures have which values?") end
        for _, l in ipairs(a.looks) do
            local look = { text = tostring(l.fixtures or ""), terms = Selection.parse(l.fixtures), presets = {}, values = {} }
            Selection.verify(look.terms)
            for _, p in ipairs(l.presets or {}) do look.presets[#look.presets + 1] = Preset.resolve(p) end
            for _, pair in ipairs(l.values or {}) do
                attributeIndex(pair[1])
                look.values[#look.values + 1] = { name = pair[1], value = percent(pair[2], tostring(pair[1])) }
            end
            if #look.presets + #look.values == 0 then fail("bad_argument", "The look for " .. look.text .. " needs a preset or values.") end
            out[#out + 1] = look
        end
        return out
    end

    -- Whether the preset is as it should be after a store, or what is wrong.
    --   want: the values that were stored;  was: the rows before
    local function presetProblem(ctx, h, want, was, mode, scope)
        local rows, modes = valuesIn(ctx, h)
        local wrong, example = 0, nil
        local function bad(ui) wrong, example = wrong + 1, example or Channel.info(ctx, ui) end
        local gives = giver(ctx, rows, modes)
        for ui, v in pairs(want) do
            local now = mode == "remove" and rows[ui] or mode ~= "remove" and gives(ui) or nil
            if mode == "remove" then if now then bad(ui) end
            elseif not now or not Value.looksSame(now, v) then bad(ui) end
            ctx:work(1)
        end
        if mode == "overwrite" then
            for ui in pairs(rows) do if not want[ui] then bad(ui) end end
        elseif scope == "Selective" then -- the others take the values of single fixtures out
            for ui, v in pairs(was) do if not want[ui] and not Value.stored(v, rows[ui]) then bad(ui) end end
        end
        if wrong == 0 then return nil end
        return (wrong == 1 and "one value is" or wrong .. " values are") .. " not as intended, for example " .. example.attribute .. " of fixture "
            .. tostring(example.fixture)
    end

    operation("preset.store", "program", "storing the preset", function(ctx, a)
        local item = resolve(ctx, "preset", a.preset, true)
        local mode, name, looks = modeOf(item, a.mode), cleanName(a.name), looksOf(a)
        local asked = a.scope and lower(a.scope) or nil
        if asked and not SCOPES[asked] then fail("bad_argument", "The scope must be Selective, Global or Universal.") end
        Edit.checkStorePreferences()
        Preview.needClean()
        for _, look in ipairs(looks) do
            for _, p in ipairs(look.presets) do
                if p.ref == item.ref and mode ~= "remove" then fail("bad_argument", "A preset cannot be made from itself.") end
            end
        end
        local before, use, problem, effect = openPlace(ctx, item, a)
        if item.h and #Obj.children(item.h) > 0 then
            fail("has_recipe", item.address .. " is made by a recipe, and MA3 would work out its values from that again. Nothing was changed. "
                .. "Store another preset.")
        end
        local was, wasFor = {}, {}
        if item.h then was, wasFor = valuesIn(ctx, item.h) end
        local pool = placeOf(ctx, "preset", item.ref)
        local poolNo = math.floor(Obj.no(pool))
        ctx.summary = (before and "Changed " or "Stored ") .. item.address

        local want, scope, dropped, build
        local function put(pv)
            build, want, dropped = { want = {}, untouched = {}, empty = Json.array({}) }, {}, {}
            for _, look in ipairs(looks) do applyLook(ctx, pv, look, build) end
            for ui, v in pairs(valuesOf(expectedRows(ctx, build))) do
                local feature = poolNo < 10 and featureOf(ui) or nil
                if feature and feature ~= poolNo then dropped[Channel.info(ctx, ui).attribute] = true else want[ui] = v end
            end
            if next(want) == nil then
                fail("bad_argument", "Preset pool " .. poolNo .. " (" .. tostring(Obj.name(pool)) .. ") does not take "
                    .. table.concat(sortedKeys(dropped), ", ") .. ". Use the pool for them, or one from 21 on, which take everything.")
            end
            -- A universal preset has one value for everybody. MA3 would keep any one of several without a word.
            local first, differs = {}, nil
            for ui, v in pairs(want) do
                local key = Channel.info(ctx, ui).attribute .. " " .. ui % 1
                first[key] = first[key] or v
                if not Value.looksSame(first[key], v) then differs = Channel.info(ctx, ui).attribute end
            end
            local usual = lower(Obj.text(item.h or pool, "PresetMode") or "")
            scope = asked or (SCOPES[usual] and usual) or "selective"
            if scope == "universal" and differs and mode ~= "remove" then
                if asked then
                    fail("bad_argument", "A Universal preset has one value for all fixtures, but these have different ones for " .. differs
                        .. ". Use scope=\"Selective\" or \"Global\".")
                end
                scope = "selective"
            end
            local broken = scope ~= "selective" and mode ~= "remove" and scopeProblem(item, use, was, wasFor, function(ui) return want[ui] end)
            if broken then fail("scope", broken .. "Use scope=\"Selective\", or store another preset.") end
            scope = scope:sub(1, 1):upper() .. scope:sub(2)
        end
        local function answer(out)
            out.not_stored = next(dropped) ~= nil and Json.array(sortedKeys(dropped)) or nil
            out.untouched = attributesOf(ctx, build.untouched, build.want)
            if #build.empty > 0 then out.fixtures_without_values = build.empty end
            out.used_in = usedIn(use)
            return out
        end
        Preview.run(ctx, "testing a preset", put) -- so that nothing is left behind when it cannot work
        if a.dry_run then
            return answer({ preset = item.ref, action = "would " .. actionOf(before, mode), values = countKeys(want), rows = rowsOut(ctx, want), scope = scope,
                holds_now = before and before.count or nil, would_stop = problem, live_effect = effect, dry_run = true })
        end
        local entry = { summary = ctx.summary .. (name and " \"" .. name .. "\"" or "") .. " (" .. actionOf(before, mode) .. ")",
            backup = before and freeSlot(ctx, item) or nil }
        local id = change(ctx, item, before, entry, function()
            if before then copyAway(ctx, item, before, entry.backup) end
            Preview.run(ctx, "storing " .. item.address, function(pv)
                put(pv)
                send(ctx, item, use, before, a.allow_live, "Store " .. item.address .. (before and " " .. MODES[mode] or "") .. " /" .. scope
                    .. " /Programmer /Active /NoConfirmation")
                local h, wrong
                if not ctx:waitFor(0.5, function()
                    h = find(ctx, "preset", item.ref)
                    wrong = h and presetProblem(ctx, h, want, was, before and mode or "overwrite", scope)
                    return h ~= nil and not wrong
                end) then
                    fail("not_applied", "MA3 said OK, but " .. (h and "in " .. item.address .. " " .. wrong or item.address .. " does not exist") .. ".")
                end
            end, function() return item.address .. " was stored." end)
            if name then decorate(ctx, item, { name = name }) end
        end, use)
        local out = shownAs(ctx, item, find(ctx, "preset", item.ref))
        out.action, out.backup, out.change_id = actionOf(before, mode), entry.backup, id
        if out.values == 0 then ctx:warn(item.address .. " is empty now.") end
        return answer(out)
    end)

    -- ---- name, color, copy, delete ----

    operation("pool.label", "program", "the label", function(ctx, a)
        local item = resolve(ctx, kindOf(a.kind), a.ref)
        changeable(item)
        local name, look = cleanName(a.name), appearanceFor(a.color)
        if not name and not look then fail("bad_argument", "Give a name, a color, or both.") end
        local before = record(ctx, item.what, item.h)
        if a.dry_run then
            return named(item, { name = Obj.name(item.h), would_be_called = name, appearance_now = before.appearance > 0 and before.appearance or nil,
                would_look_like = look and look.name, dry_run = true })
        end
        local what = {}
        if name then what[1] = "\"" .. name .. "\"" end
        if look then what[#what + 1] = "appearance " .. tostring(look.name) end
        local summary = "Labeled " .. item.address .. " " .. table.concat(what, ", ") .. ", which was called \"" .. tostring(Obj.name(item.h)) .. "\""
        local id = change(ctx, item, before, { summary = summary },
            function() decorate(ctx, item, { name = name, appearance = look and makeAppearance(ctx, look) }) end)
        local shows = Obj.field(item.h, "Appearance")
        return named(item, { name = Obj.name(item.h), was_called = before.name ~= "" and before.name or nil,
            appearance = Obj.is(shows) and Obj.name(shows) or nil, change_id = id })
    end)

    operation("pool.copy", "program", "copying", function(ctx, a)
        local what = kindOf(a.kind)
        local from, item, name = resolve(ctx, what, a.source), resolve(ctx, what, a.target, true), cleanName(a.name)
        if from.ref == item.ref then fail("bad_argument", "The copy needs another number than the original.") end
        if what == "preset" and from.ref:match("^%d+") ~= item.ref:match("^%d+") and tonumber(item.ref:match("^%d+")) < 21 then
            fail("bad_argument", "A preset can be copied inside its own pool, or into one from 21 on, which take everything.")
        end
        local source = record(ctx, what, from.h)
        local before, use, problem, effect = openPlace(ctx, item, a)
        if before and what == "preset" then
            local own, ownFor = valuesIn(ctx, from.h)
            local new, was, wasFor = giver(ctx, own, ownFor), valuesIn(ctx, item.h)
            local broken = scopeProblem(item, use, was, wasFor, function(ui) return not own[ui] and new(ui) end)
            if broken then fail("scope", broken .. "Copy it to a free number.") end
        end
        ctx.summary = "Copied " .. from.address .. " to " .. item.address
        if a.dry_run then
            return named(item, { action = before and "would overwrite" or "would create", copy_of = Obj.name(from.h), used_in = usedIn(use),
                would_stop = problem, live_effect = effect, dry_run = true })
        end
        local entry = { summary = ctx.summary, backup = before and freeSlot(ctx, item) or nil }
        local id = change(ctx, item, before, entry, function()
            if before then copyAway(ctx, item, before, entry.backup) end
            send(ctx, item, use, before, a.allow_live,
                "Copy " .. from.address .. " At " .. item.address .. (before and " /Overwrite" or "") .. " /NoConfirmation")
            if not ctx:waitFor(0.5, function()
                local h = find(ctx, what, item.ref)
                return h ~= nil and contentPrint(ctx, what, h) == source.print
            end) then
                fail("not_applied", "MA3 said OK, but " .. item.address .. " is not the same as " .. from.address .. ".")
            end
            if name then decorate(ctx, item, { name = name }) end
        end, use)
        local out = shownAs(ctx, item, find(ctx, what, item.ref))
        out.action, out.used_in, out.backup, out.change_id = before and "overwrite" or "create", usedIn(use), entry.backup, id
        return out
    end)

    local KEPT = " still exists with another number, and whatever uses it follows it there. The operator can delete it at the console for good; "
        .. "cues then keep plain values and recipes lose theirs."

    operation("pool.delete", "program", "deleting", function(ctx, a)
        local item = resolve(ctx, kindOf(a.kind), a.ref)
        changeable(item)
        local before, use = record(ctx, item.what, item.h), usersOf(ctx, item)
        local used = usedIn(use)
        tellBackups(ctx, item, use, true)
        local problem = used and not a.override and item.address .. " \"" .. tostring(Obj.name(item.h)) .. "\" is in use: " .. usedText(used)
            .. ". Nothing was changed. Ask the operator; override=True goes on." or nil
        local entry = { summary = "Deleted " .. item.address .. " \"" .. tostring(Obj.name(item.h)) .. "\"", moved = freeSlot(ctx, item) }
        ctx.summary = entry.summary
        local out = named(item, { name = Obj.name(item.h), used_in = used, held = sizeOf(item.what, before) })
        if a.dry_run then
            out.action, out.would_stop, out.dry_run = "would delete", problem, true
            return out
        end
        if problem then fail("in_use", problem) end
        out.change_id = change(ctx, item, before, entry, function()
            move(ctx, item, entry.moved, before)
            decorate(ctx, { what = item.what, ref = entry.moved, address = address(item.what, entry.moved) }, { name = backupName(item, before) })
        end)
        out.action, out.moved_to = "deleted", entry.moved
        if used then ctx:warn(address(item.what, entry.moved) .. KEPT) end
        return out
    end)

    -- ---- undo ----

    -- For other tools that make a new preset: the undo moves it to the backups, and everything that uses it goes along.
    --   entry: at least a summary;  run() makes the preset
    function Thing.newPreset(ctx, ref, entry, run)
        return change(ctx, resolve(ctx, "preset", ref, true), nil, entry, run)
    end

    Thing.undo.pool = function(ctx, c, a)
        local what, ref = kindOf(c.what), tostring(c.ref)
        local item = { what = what, ref = ref, h = find(ctx, what, ref), address = address(what, ref) }
        local now, before, after = record(ctx, what, item.h), c.before, c.after
        local interrupted = not after and not c.gone and (c.unknown or c.state == "started") -- nobody noted what came out of it
        if interrupted then after = now end
        local entry = { undo_of = c.id, summary = undoneText(c.summary) }
        local does, newer, blocked, use, run = nil, {}, nil, usersOf(ctx, item), nil
        local effect
        changeable(item)

        if not before and not after then
            blocked = "Nothing came out of this change, so there is nothing to undo."
        elseif not before then
            -- It was new. It goes where deleted ones go.
            does = "take " .. item.address .. " out of the pool"
            if not now then
                blocked = item.address .. " does not exist any more."
            else
                if now.print ~= after.print then newer[1] = "it holds something else now" end
                local used = usedIn(use)
                if used then newer[#newer + 1] = "it is in use: " .. usedText(used) end
                tellBackups(ctx, item, use, true)
                entry.moved = freeSlot(ctx, item)
                run = function()
                    if used then ctx:warn(address(what, entry.moved) .. KEPT) end
                    move(ctx, item, entry.moved, now)
                    decorate(ctx, { what = what, ref = entry.moved, address = address(what, entry.moved) }, { name = backupName(item, now) })
                end
            end
        elseif not after then
            local from = c.moved and { what = what, ref = c.moved, h = find(ctx, what, c.moved), address = address(what, c.moved) }
            does = "put " .. item.address .. " back, with everything that uses it"
            if now then
                blocked = "There is something else in " .. item.address .. " now: \"" .. tostring(Obj.name(item.h)) .. "\". Move or delete it first."
            elseif not from or not from.h then
                blocked = "The backup " .. (from and from.address .. " " or "") .. "does not exist any more, so " .. item.address .. " cannot come back."
            else
                local kept = record(ctx, what, from.h)
                if kept.print ~= before.print then newer[1] = "the backup " .. from.address .. " holds something else now" end
                run = function()
                    move(ctx, from, ref, kept)
                    decorate(ctx, item, { name = before.name })
                end
            end
        elseif not now then
            blocked = item.address .. " does not exist any more."
        else
            local want, content = {}, before.print ~= after.print
            local parts = {}
            for _, field in ipairs({ "name", "appearance", "note" }) do
                if before[field] ~= after[field] then
                    want[field], parts[#parts + 1] = before[field], field
                    if now[field] ~= after[field] and now[field] ~= before[field] then newer[#newer + 1] = "its " .. field .. " was changed" end
                else
                    want[field] = now[field] -- a copy brings its own along
                end
            end
            if content then
                table.insert(parts, 1, "content")
                if now.print ~= after.print and now.print ~= before.print then newer[#newer + 1] = "it holds something else" end
                local old = c.backup and find(ctx, what, c.backup)
                if now.print == before.print then
                    content = false
                elseif not old or contentPrint(ctx, what, old) ~= before.print then
                    blocked = "The backup " .. (c.backup and address(what, c.backup) .. " " or "") .. "is gone or was changed, so the old content of "
                        .. item.address .. " cannot come back."
                else
                    effect = onStage(ctx, item, use, true)
                    entry.backup = freeSlot(ctx, item)
                end
            end
            if #parts == 0 then blocked = "Nothing came out of this change, so there is nothing to undo." end
            does = "put back the " .. table.concat(parts, " and the ") .. " of " .. item.address
            run = function()
                if content then
                    copyAway(ctx, item, now, entry.backup)
                    send(ctx, item, use, now, a.allow_live, "Copy " .. address(what, c.backup) .. " At " .. item.address .. " /Overwrite /NoConfirmation")
                    if not ctx:waitFor(0.5, function() return contentPrint(ctx, what, find(ctx, what, ref)) == before.print end) then
                        fail("not_applied", "MA3 said OK, but the old content of " .. item.address .. " did not come back.")
                    end
                end
                decorate(ctx, item, want)
            end
        end

        local problem = blocked
        if not blocked and not a.override then
            if interrupted then
                problem = "This change was interrupted, so it is not known what it did to " .. item.address .. ", or whether somebody changed it since then. "
                    .. "Nothing was undone. Look at it; override=True undoes the change anyway."
            elseif #newer > 0 then
                problem = "Somebody changed " .. item.address .. " since then: " .. table.concat(newer, "; ")
                    .. ". Nothing was undone. To go on anyway, use override=True."
            end
        end
        if a.dry_run then
            return { dry_run = true, summary = c.summary, does = Json.array({ does }), would_stop = problem or nil, live_effect = effect,
                used_in = effect and usedIn(use) or nil }
        end
        if problem then fail(blocked and "cannot_undo" or interrupted and "interrupted" or "changed", problem) end
        Stage.permit(ctx, effect, a.allow_live)
        ctx.summary = entry.summary
        local id = change(ctx, item, now, entry, run, entry.backup and use)
        return { undone = c.id, summary = c.summary, does = Json.array({ does }), change_id = id }
    end
end)() end
-- end groups


-- ---- recipes, phasers and MAtricks --------------------------------------------

-- begin recipes
do
    -- A recipe line belongs to a part of a cue or to a preset: a group, a preset, and how the values are spread
    -- over the fixtures (MAtricks). MA3 makes ("cooks") the values of the part from its lines by itself, after
    -- every single change of a line. So a line is never changed in the cue itself: that would put each step in
    -- between on stage. It is changed in a copy of the cue in the backup sequence, the draft. What comes out
    -- there is known before the cue is touched, and one copy of the part brings it in.

    -- What can be set, by the name that MA3 has for it. "range" has a From and a To.
    local FIELDS, KINDS = {}, {}
    local function field(name, kind, min, max)
        FIELDS[#FIELDS + 1] = name
        KINDS[lower(name)] = { name = name, kind = kind, min = min, max = max }
    end
    for _, axis in ipairs({ "X", "Y", "Z" }) do
        field(axis, "whole", 0, 10000)
        for _, name in ipairs({ "Wings", "Group", "Block", "Width" }) do field(axis .. name, "whole", 0, 10000) end
        for _, name in ipairs({ "Shift", "Shuffle" }) do field(axis .. name, "whole", -10000, 10000) end
        for _, side in ipairs({ "From", "To" }) do
            field("Phase" .. side .. axis, "number", -36000, 36000)
            field("Speed" .. side .. axis, "number", 0, 10000)
            field("Fade" .. side .. axis, "number", 0, 86400)
            field("Delay" .. side .. axis, "number", 0, 86400)
        end
        for _, name in ipairs({ "Inv", "InvB", "InvG", "InvW" }) do field(axis .. name, "yes") end
        field("Invert" .. axis, "yes")
    end
    for _, name in ipairs({ "PhaserTransform", "SpeedMasterOverride" }) do field(name, "word") end

    -- A field as it is set on this object itself, or nil. What it only has from its MAtricks is shown in <>.
    local function own(h, f)
        local text = Obj.text(h, f.name)
        if text == nil or text == "" or text == "None" or text == "nil" or Obj.shown(h, f.name):match("^<.*>$") then return nil end
        if f.kind == "yes" then if lower(text) == "yes" then return true end return nil end
        if f.kind == "word" then return text end
        -- The text of a speed is in Hz, and the raw value of a negative shift is a huge number.
        return tonumber(f.kind == "whole" and text or Obj.get(h, f.name))
    end

    local function fieldsOn(h)
        local out = {}
        for _, name in ipairs(FIELDS) do out[name] = own(h, KINDS[lower(name)]) end
        return next(out) and out or nil
    end

    -- What a line refers to, as an object or nil.
    local function refersTo(h, name)
        local v = Obj.get(h, name)
        return Obj.is(v) and Obj.alive(v) and v or nil
    end

    -- The lines of a part as a text, for its fingerprint, or nil when it has none.
    function Cue.recipes(ctx, part)
        local out = {}
        for i, h in ipairs(Obj.children(part)) do
            out[#out + 1] = "line " .. i
            for _, name in ipairs({ "Selection", "Values", "MAtricks", "Filter" }) do
                local v = refersTo(h, name)
                out[#out + 1] = v and Obj.addr(v) or "-"
            end
            if not refersTo(h, "Selection") or not refersTo(h, "Values") then out[#out + 1] = Obj.name(h) or "-" end
            out[#out + 1] = Obj.text(h, "Enabled") or "-"
            local fields = fieldsOn(h) or {}
            for _, name in ipairs(sortedKeys(fields)) do out[#out + 1] = name .. "=" .. tostring(fields[name]) end
            ctx:work(20)
        end
        return #out > 0 and table.concat(out, " ") or nil
    end

    local function numbered(h) return h and trim((Obj.no(h) or "") .. " " .. (Obj.name(h) or "")) or nil end

    local function lineOut(i, h)
        local values = refersTo(h, "Values")
        return {
            line = i, name = Obj.name(h), group = numbered(refersTo(h, "Selection")),
            -- A phaser of the console has a generator there, for example "Sine", and that is no preset.
            preset = values and (Obj.class(values) == "Preset" and trim((Preset.ref(values) or "") .. " " .. (Obj.name(values) or ""))
                or Obj.name(values)) or nil,
            matricks = numbered(refersTo(h, "MAtricks")), filter = numbered(refersTo(h, "Filter")),
            enabled = lower(Obj.text(h, "Enabled") or "yes") == "yes", settings = fieldsOn(h),
            makes_nothing = lower(Obj.text(h, "EmptyLastCooking") or "") == "yes" or nil,
        }
    end

    local function linesOut(ctx, h)
        local out = Json.array({})
        for i, line in ipairs(Obj.children(h)) do
            out[i] = lineOut(i, line)
            ctx:work(20)
        end
        return out
    end

    operation("recipe.get", "read", "the query", function(ctx, a)
        if a.preset then
            local p = Preset.resolve(a.preset)
            return { preset = p.ref, name = p.name, lines = linesOut(ctx, p.h) }
        end
        local seq, k = Seq.resolve(ctx, a.sequence), cueNumber(a.cue)
        local snap = Cue.snapshot(ctx, Cue.need(seq, k))
        local out, byHand = sequenceHead(seq), 0
        out.cue, out.k, out.name, out.parts = cueText(k), k, snap.props.name, Json.array({})
        for _, p in ipairs(snap.parts) do
            local cooked = 0
            for _, v in pairs(p.rows) do if v.cooked then cooked = cooked + 1 end end
            byHand = byHand + p.count - cooked
            if a.part == nil or p.no == a.part then
                table.insert(out.parts, { part = p.no, lines = linesOut(ctx, p.h), cooked_values = cooked, other_values = p.count - cooked })
            end
        end
        if #out.parts == 0 then fail("not_found", Cue.address(seq, k) .. " has no part " .. tostring(a.part) .. ".") end
        -- The lines tell everything about a cue only when nothing else is in it.
        out.print = printOf(snap, byHand == 0 and snap.readable and (a.part == nil or #snap.parts == 1))
        return out
    end)

    local function poolOf(name)
        local ok, pool = pcall(function() return DataPool()[name] end)
        if not ok or not pool then fail("unreadable", "The pool \"" .. name .. "\" cannot be read.") end
        return pool
    end

    -- An object of a pool by its number or name.   word: "Group" as the console and a person call it
    local function pooled(pool, word, text)
        local s = trim(text)
        if lower(s:sub(1, #word + 1)) == lower(word) .. " " then s = trim(s:sub(#word + 2)) end
        s = s:match('^"(.*)"$') or s
        local found = {}
        for _, h in ipairs(Obj.children(poolOf(pool))) do
            if Obj.no(h) == tonumber(s) or (not tonumber(s) and lower(Obj.name(h) or "") == lower(s)) then found[#found + 1] = h end
        end
        if #found == 0 then fail("not_found", "There is no " .. word .. " \"" .. s .. "\".") end
        if #found > 1 then fail("ambiguous", "Several of " .. pool .. " are called \"" .. s .. "\". Use the number.") end
        return { h = found[1], addr = Obj.addr(found[1]), text = word .. " " .. Obj.no(found[1]) }
    end

    operation("matricks.list", "read", "the list", function(ctx)
        local out = Json.array({})
        for _, h in ipairs(Obj.children(poolOf("MAtricks"))) do
            out[#out + 1] = { no = Obj.no(h), name = Obj.name(h), settings = fieldsOn(h) }
            ctx:work(20)
        end
        return { matricks = out, total_count = #out }
    end)

    -- What was asked for as { { name, kind, value, text } }. A value of false takes the field away.
    local function wantedFields(set)
        local out = {}
        for key, v in pairs(type(set) == "table" and set or {}) do
            local f = KINDS[lower(tostring(key))]
            if not f then
                fail("bad_argument", "A recipe has no setting \"" .. tostring(key) .. "\". There are: " .. table.concat(FIELDS, ", ") .. ".")
            end
            local w = { name = f.name, kind = f.kind }
            if v == false or lower(tostring(v)) == "none" or lower(tostring(v)) == "no" then
                w.value, w.text = false, f.kind == "yes" and "No" or f.name == "SpeedMasterOverride" and "" or "None"
            elseif f.kind == "yes" then
                if v ~= true and lower(tostring(v)) ~= "yes" then fail("bad_argument", f.name .. " must be true or false.") end
                w.value, w.text = true, "Yes"
            elseif f.kind == "word" then
                if type(v) ~= "string" or not v:match("^[A-Za-z0-9 ]+$") then fail("bad_argument", f.name .. " must be a word, as the console shows it.") end
                w.value, w.text = v, v
            else
                if type(v) ~= "number" or v ~= v or v < f.min or v > f.max or (f.kind == "whole" and v ~= math.floor(v)) then
                    fail("bad_argument", f.name .. " must be a "
                        .. (f.kind == "whole" and "whole " or "") .. "number from " .. f.min .. " to " .. f.max .. ", or \"none\".")
                end
                w.value = v
                w.text = f.kind == "whole" and string.format("%d", math.floor(v)) or (string.format("%.4f", v):gsub(",", "."))
                if f.kind == "whole" and v == 0 and not f.name:match("^[XYZ]$") then w.value = false end -- the console has no 0 there
            end
            out[#out + 1] = w
        end
        table.sort(out, function(x, y) return x.name < y.name end)
        return out
    end

    local function matches(h, w)
        local now = own(h, w)
        if w.value == false then return now == nil end
        if type(w.value) == "number" then return type(now) == "number" and math.abs(now - w.value) <= 0.006 end
        return lower(tostring(now)) == lower(tostring(w.value))
    end

    -- The lines of a part of a cue, nil when the part does not exist.
    local function linesOf(seq, k, part)
        local h = Cue.find(seq, k)
        local p = h and Cue.part(h, part)
        return p and Obj.children(p) or nil
    end

    -- Reads a cue until it does not change any more: MA3 cooks a moment after a command.
    local function settled(ctx, seq, k)
        local snap
        for _ = 1, 20 do
            ctx:pause(0.05)
            local h = Cue.find(seq, k)
            local now = h and Cue.snapshot(ctx, h) or nil
            if now and snap and now.print.values == snap.print.values then return now end
            snap = now
        end
        return snap
    end

    local WHERE = "The cue itself was not touched."

    -- Changes the recipe lines of one part of a cue, see the start of this block.
    --   what:  for the change log and the messages
    --   run(draft, k, address): changes the draft, cue k of the sequence "draft". address: of its part. Returns what
    --          goes into the answer
    local function edit(ctx, a, seq, k, part, snap, known, what, run)
        local steps = { { k = k, touches = true, trigger = not snap and Edit.triggerAfter(seq, k) or nil } }
        Stage.permit(ctx, Stage.effect(ctx, seq, steps), a.allow_live)
        ctx:openUndo("MCP: recipe in cue " .. cueText(k))
        local backup = a.backup ~= false and Backup.copy(ctx, seq, k, snap, true) or nil
        local draft = Backup.ready(ctx)
        local cues = Seq.cues(draft)
        local dk = ((#cues > 0 and cues[#cues].k // 1000 or 0) + 1) * 1000
        local address = Cue.address(draft, dk)
        local entry, was, before, final, new, out, target = nil, nil, nil, nil, nil, nil, nil
        local ok, err = pcall(function()
            ctx.step = "working on a copy of the cue"
            if snap then
                local source = Cue.find(seq, k)
                if not source then Cue.unchanged(ctx, seq, k, snap) end
                copyCue(ctx, Cue.address(seq, k), source, address, false)
                local copy = settled(ctx, draft, dk)
                if not copy or copy.print.values ~= snap.print.values then
                    Cue.unchanged(ctx, seq, k, snap)
                    fail("not_applied", "MA3 said OK, but the copy to work on is not the same as cue " .. cueText(k) .. ". " .. WHERE)
                end
            end
            out = run(draft, dk, Cue.address(draft, dk, part))
            new = settled(ctx, draft, dk)
            if not new or not new.readable then fail("unreadable", "The console does not hand out what the recipe makes. " .. WHERE) end
            local line = out.line and linesOf(draft, dk, part)[out.line]
            out.recipe = line and lineOut(out.line, line) or nil
            if out.recipe and out.recipe.enabled and out.recipe.makes_nothing then
                fail("nothing_applied", "This recipe makes no values: the preset has nothing for these fixtures, or the settings leave no fixture over"
                    .. " (the console names: " .. tostring(Obj.text(line, "FailedCookedPart")) .. "). " .. WHERE)
            end

            local page = pageWith(k, new.parts, fieldsOf((snap or new).props))
            steps[1].silent = true -- after copying a part, MA3 writes nothing into other cues
            steps[1].edit = function(book) return Book.with(book, k, page) end
            before = Book.open(ctx, seq)
            if snap then before = Book.with(before, k, pageOf(k, snap)) end
            target = { k = k, part = part, action = snap and "recipe" or "create", before = Cue.record(snap), backup = backup, read = known or nil }
            ctx.step = "changing the cue"
            was = changeValues(ctx, seq, k, snap, nil, steps, {}, a.allow_live, function()
                entry = Log.begin(ctx, { kind = "cue", sequence = seq.no, targets = Json.array({ target }), behind = reachedFrom(before, k),
                    summary = what .. " in sequence " .. seq.no .. " cue " .. cueText(k) .. (part > 0 and " part " .. part or "") })
                local old = {}
                for _, p in ipairs(snap and snap.parts or {}) do old[p.no] = Cue.valuesPrint(ctx, { p }) end
                -- This part comes first: as long as it cooks the same values, MA3 drops them from a copy of another one.
                local order = { part }
                for _, p in ipairs(new.parts) do if p.no ~= part then order[#order + 1] = p.no end end
                local now = {}
                for _, p in ipairs(new.parts) do now[p.no] = Cue.valuesPrint(ctx, { p }) end
                for _, no in ipairs(order) do
                    if old[no] ~= now[no] then copyPart(ctx, address, Cue.address(seq, k), no, true) end
                end
            end)
            final = settled(ctx, seq, k)
            if not final or final.print.values ~= new.print.values then
                fail("stored_wrong", "MA3 said OK, but cue " .. cueText(k) .. " does not hold what the recipe makes.")
            end
        end)

        -- From here on nothing is changed any more, only cleaned up and written down.
        local wasCleaning = ctx.cleaning
        ctx.cleaning, ctx.guard = true, nil
        local gone, problem = pcall(function()
            if not Cue.find(draft, dk) then return end
            ctx:cmd("Delete " .. address .. " /NoConfirmation")
            if not ctx:waitFor(0.5, function() return Cue.find(draft, dk) == nil end) then error("it is still there", 0) end
        end)
        if not gone then
            ctx:warn("The copy that I worked on, cue " .. cueText(dk) .. " of sequence " .. draft.no
                .. " (" .. BACKUP_SEQUENCE_NAME .. "), could not be deleted: "
                .. (type(problem) == "table" and problem.message or tostring(problem)) .. ". It does no harm.")
        end
        if entry then
            if not ok then
                pcall(function()
                    local h = Cue.find(seq, k)
                    final = h and Cue.snapshot(ctx, h) or nil
                end)
                if type(err) ~= "table" then err = { code = "plugin_error", message = "The plugin ran into an error: " .. tostring(err) } end
                err.message = err.message .. " Look at the cue, or put the old state back with ma3_undo_change(\"" .. entry.id .. "\")."
            end
            target.after, target.gone = Cue.record(final), not final or nil
            Log.close(ctx, entry, ok, err)
        end
        if not ok then
            -- Only the copy was changed so far.
            ctx.touched = false
            error(err, 0)
        end

        local function count(cue)
            local n, rows = 0, {}
            for _, p in ipairs(cue and cue.parts or {}) do for ui, v in pairs(p.rows) do rows[p.no .. " " .. ui], n = Value.canon(v), n + 1 end end
            return rows, n
        end
        local old, now, changed = count(snap), count(final), 0
        for key, v in pairs(now) do if old[key] ~= v then changed = changed + 1 end end
        for key in pairs(old) do if now[key] == nil then changed = changed + 1 end end
        out.part, out.values_changed, out.change_id, out.backup = part > 0 and part or nil, changed, entry.id, backupInfo(backup)
        local replaced = 0
        for _, p in ipairs(snap and snap.parts or {}) do
            local rows = Cue.rowsOf(final, p.no)
            for ui, v in pairs(p.rows) do if not v.cooked and (not rows[ui] or rows[ui].cooked) then replaced = replaced + 1 end end
        end
        if replaced > 0 then
            ctx:warn(replaced .. " values that were stored in the cue without a recipe are gone, the recipe makes them now. Deleting the recipe does not bring"
                .. " them back, ma3_undo_change does.")
        end
        local names = snap and fieldNames(fieldsOf(snap.props), fieldsOf(final.props)) or {}
        if #names > 0 then ctx:warn("Somebody or MA3 also changed " .. table.concat(names, ", ") .. " of the cue. Please look at it.") end
        if out.recipe and out.recipe.enabled and changed == 0 then
            ctx:warn("Nothing about the values of the cue is different now. Values that were stored without a recipe, or a later line, can hide this one.")
        end
        local after = Book.with(before, k, pageOf(k, final))
        out.tracks_into = Book.later(ctx, before, after, k)
        tellOpen(ctx, after, out.tracks_into)
        Stage.moved(ctx, seq, was, before, after, k, not snap and k or nil)
        ctx.cleaning = wasCleaning
        noteNext(ctx, seq, k)
        out.print = known and final.print or nil
        return out
    end

    -- What both tools start with.
    local function start(ctx, a, new)
        Preview.needClean()
        local seq, k, part = Seq.resolve(ctx, a.sequence), cueNumber(a.cue), integer(a.part, "The part", 0, 255, 0)
        checkEditable(seq, k)
        local h = new and Cue.find(seq, k) or (not new and Cue.need(seq, k)) or nil
        local snap = h and Cue.snapshot(ctx, h) or nil
        local lines = h and linesOf(seq, k, part) or {}
        if a.line and not lines[a.line] then
            fail("not_found", Cue.address(seq, k, part) .. " has no recipe line " .. tostring(a.line)
                .. ", it has " .. #lines .. ". ma3_get_recipes shows them.")
        end
        local problem, known = Cue.guard(seq, k, snap, a.seen, a.override, "values", a.dry_run)
        local out = sequenceHead(seq)
        out.cue, out.k = cueText(k), k
        local function dry(does)
            out.k, out.dry_run, out.does, out.exists = nil, true, does, h ~= nil
            out.recipe = a.line and lineOut(a.line, lines[a.line]) or nil
            out.would_stop = problem and problem.message or nil
            out.live_effect = Stage.effect(ctx, seq, { { k = k, touches = true, trigger = not snap and Edit.triggerAfter(seq, k) or nil } })
            return out
        end
        local function change(what, run)
            for key, v in pairs(edit(ctx, a, seq, k, part, snap, known, what, run)) do out[key] = v end
            return out
        end
        return dry, change, part, #lines
    end

    local function assign(ctx, address, h, what, property)
        ctx:cmd("Assign " .. what.text .. " At " .. address .. " /NoConfirmation", true)
        if not ctx:waitFor(0.5, function() local v = refersTo(h, property) return v and Obj.addr(v) == what.addr end) then
            fail("not_applied", "MA3 said OK, but " .. what.text .. " is not in the recipe. " .. WHERE)
        end
    end

    -- MA3 cooks by itself, but there are two things that it only does with this command: a line takes the place of
    -- values that were stored by hand, and what a line had taken out of other parts comes back when it goes away.
    -- It replaces the values by hand under every line of the cue. So this is not sent without need.
    --   new: the line has another group or preset now
    local function cook(ctx, draft, k, new)
        local h = Cue.find(draft, k)
        if not new and not (h and #Cue.parts(h) > 1) then return end
        ctx:cmd("Cook " .. Cue.address(draft, k) .. " /Merge /NoConfirmation", true)
    end

    operation("recipe.set", "program", "the recipe", function(ctx, a)
        if a.line ~= nil then a.line = integer(a.line, "The line", 1, 1000) end
        local group = a.group and pooled("Groups", "Group", a.group) or nil
        local preset = a.preset and Preset.resolve(a.preset) or nil
        if preset then preset.text = "Preset " .. preset.ref end
        local noMatricks = a.matricks ~= nil and lower(trim(a.matricks)) == "none"
        local matricks = a.matricks ~= nil and not noMatricks and pooled("MAtricks", "MAtricks", a.matricks) or nil
        local fields = {}
        for _, w in ipairs(wantedFields(a.set)) do
            if a.line or w.value ~= false then fields[#fields + 1] = w end -- a new line has nothing to clear
        end
        if not a.line and not (group and preset) then fail("bad_argument", "A new recipe line needs a group and a preset.") end
        if a.line and not (group or preset or matricks or noMatricks or a.enabled ~= nil or #fields > 0) then
            fail("bad_argument", "There is nothing to change: pass what line " .. a.line .. " should get.")
        end
        local does = Json.array({})
        for _, x in ipairs({ group or false, preset or false, matricks or false }) do if x then does[#does + 1] = x.text end end
        if noMatricks then does[#does + 1] = "no MAtricks" end
        for _, w in ipairs(fields) do does[#does + 1] = w.name .. " " .. (w.text == "" and "None" or type(w.value) == "number" and plain(w.value) or w.text) end
        if a.enabled ~= nil then does[#does + 1] = a.enabled and "switched on" or "switched off" end

        local dry, change, part, count = start(ctx, a, true)
        local what = (a.line and "Changed recipe line " .. a.line or "Added recipe line " .. count + 1) .. " (" .. table.concat(does, ", ") .. ")"
        if a.dry_run then return dry(does) end
        return change(what, function(draft, k, address)
            local no = a.line
            if not no then
                -- A store takes what is in the programmer into the line, and in Preview with an empty one that is nothing.
                Preview.run(ctx, "adding a recipe line", function()
                    ctx:cmd("Store " .. address .. "." .. (count + 1) .. " /NoConfirmation", true)
                end, function() return WHERE end)
                no = count + 1
            end
            local lines
            ctx:waitFor(0.5, function() lines = linesOf(draft, k, part) return lines and #lines == math.max(count, no) end)
            local h = lines and #lines == math.max(count, no) and lines[no]
            if not h then fail("not_applied", "MA3 said OK, but it did not make a recipe line. " .. WHERE) end
            local line = address .. "." .. no
            if group then assign(ctx, line, h, group, "Selection") end
            if matricks then assign(ctx, line, h, matricks, "MAtricks") end
            local function set(name, text, done)
                ctx:cmd("Set " .. line .. ' Property "' .. name .. '" "' .. text .. '"', true)
                if not ctx:waitFor(0.5, done) then
                    fail("not_applied", "MA3 said OK, but " .. name .. " of the recipe is \"" .. tostring(Obj.text(h, name))
                        .. "\" and not \"" .. text .. "\". " .. WHERE)
                end
            end
            if noMatricks then set("MAtricks", "", function() return not refersTo(h, "MAtricks") end) end
            for _, w in ipairs(fields) do set(w.name, w.text, function() return matches(h, w) end) end
            if a.enabled ~= nil then
                set("Enabled", a.enabled and "Yes" or "No", function() return (lower(Obj.text(h, "Enabled") or "") == "yes") == a.enabled end)
            end
            if preset then assign(ctx, line, h, preset, "Values") end
            cook(ctx, draft, k, group or preset)
            return { line = no, does = does }
        end)
    end)

    operation("recipe.delete", "program", "deleting a recipe", function(ctx, a)
        a.line = integer(a.line, "The line", 1, 1000)
        local dry, change, part, count = start(ctx, a, false)
        if a.dry_run then return dry(Json.array({ "delete line " .. a.line .. " and the values that it makes" })) end
        return change("Deleted recipe line " .. a.line, function(draft, k, address)
            ctx:cmd("Delete " .. address .. "." .. a.line .. " /NoConfirmation", true)
            if not ctx:waitFor(0.5, function() local lines = linesOf(draft, k, part) return lines and #lines == count - 1 end) then
                fail("not_applied", "MA3 said OK, but the recipe line is still there. " .. WHERE)
            end
            cook(ctx, draft, k)
            return { deleted_line = a.line, lines_left = count - 1 }
        end)
    end)

    -- Whether a line of this part takes its values from the preset at this address.
    function Cue.usesPreset(part, address)
        for _, line in ipairs(Obj.children(part)) do
            local v = refersTo(line, "Values")
            if v and Obj.addr(v) == address then return true end
        end
        return false
    end
end

-- Phaser presets. In a block of its own: Lua allows 200 local variables at a time.
do
    -- The attributes of a preset as { [attribute] = value }, see Value. A universal preset holds one fixture.
    local function presetRows(ctx, h)
        local ok, data = pcall(function() return GetPresetData(h, false, false) end)
        local rows, out = {}, {}
        for key, d in pairs(ok and type(data) == "table" and data or {}) do
            if type(key) == "number" and type(d) == "table" then Value.read(rows, tonumber(d.ui_channel_index) or key, d) end
        end
        for ui, v in pairs(rows) do
            local name = Channel.info(ctx, ui).attribute .. (ui % 1 == 0 and "" or " relative")
            out[name] = out[name] or v
        end
        return out, countKeys(rows)
    end

    -- One number for every step, or a list with one for each.
    local function perStep(v, what, steps, default)
        if v == nil then v = default end
        if type(v) ~= "table" then v = { v } end
        if #v ~= 1 and #v ~= steps then fail("bad_argument", what .. " needs one number, or one for each of the " .. steps .. " steps.") end
        local out = {}
        for i = 1, steps do out[i] = percent(v[i] or v[1], what) end
        return out
    end

    -- What SetProgPhaser needs, checked:  { ref, pool, name, items = { { name, index, value } } }
    local function phaserOf(a)
        local pool, no = trim(a.preset or ""):gsub("^[Pp]reset +", ""):match("^(%d+)%.(%d+)$")
        pool, no = tonumber(pool), tonumber(no)
        if not no or no < 1 or no > 9999 then fail("bad_argument", "The preset must be a pool and a number, for example \"21.40\".") end
        local there
        for _, p in ipairs(Preset.pools()) do there = there or (Obj.no(p) == pool and p) end
        if not there then fail("not_found", "There is no preset pool " .. pool .. ".") end
        local p = { pool = there, no = no, ref = pool .. "." .. no, name = cleanName(a.name), items = {} }
        local speed = a.speed
        if speed ~= nil and (type(speed) ~= "number" or speed ~= speed or speed < 0 or speed > 1000) then
            fail("bad_argument", "speed must be a number of beats per minute from 0 to 1000.")
        end
        for _, w in ipairs(type(a.attributes) == "table" and a.attributes or {}) do
            local name, levels = w.attribute, type(w.values) == "table" and w.values or {}
            local item = { name = name, index = attributeIndex(name), value = { speed = speed and speed / 60 or nil, phase = w.phase or 0, measure = 100 } }
            if #levels < 2 or #levels > 32 then fail("bad_argument", tostring(name) .. " needs 2 to 32 steps.") end
            if type(item.value.phase) ~= "number" or item.value.phase ~= item.value.phase or math.abs(item.value.phase) > 360 then
                fail("bad_argument", "The phase of " .. name .. " must be from -360 to 360 degrees.")
            end
            local width, trans = perStep(a.width, "width", #levels, 100), perStep(a.transition, "transition", #levels, 100)
            local accel, decel = perStep(a.accel, "accel", #levels, 0), perStep(a.decel, "decel", #levels, 0)
            for i, level in ipairs(levels) do
                if type(level) ~= "number" or level ~= level or level > 100 or level < (a.relative and -100 or 0) then
                    fail("bad_argument", "The values of " .. name .. " must be from " .. (a.relative and "-100" or "0") .. " to 100.")
                end
                item.value[i] = { [a.relative and "relative" or "absolute"] = level, width = width[i], trans = trans[i], accel = accel[i], decel = decel[i] }
            end
            for _, other in ipairs(p.items) do if other.index == item.index then fail("bad_argument", name .. " is in the list twice.") end end
            p.items[#p.items + 1] = item
        end
        if #p.items == 0 or #p.items > 32 then fail("bad_argument", "A phaser needs 1 to 32 attributes.") end
        return p
    end

    local function presetAt(p)
        for _, h in ipairs(Obj.children(p.pool)) do if Obj.no(h) == p.no then return h end end
        return nil
    end

    -- A fixture that has all of these attributes itself. The preset is universal: which one it is does not matter.
    local function modelFixture(ctx, items)
        for sf = 0, Fixture.count() - 1 do
            local channels = {}
            for _, item in ipairs(items) do
                local ui = Channel.of(sf, item.index)
                if not ui then channels = nil break end
                channels[item.name] = ui
            end
            if channels then return channels end
            ctx:work(#items)
        end
        fail("nothing_applied", "No fixture in the patch has all of these attributes. Make one preset for each kind of attribute.")
    end

    -- Stores the preset and reads it back.   entry: of the change log
    local function storePhaser(ctx, p, a, entry)
        local channels, rows = modelFixture(ctx, p.items), {}
        Preview.run(ctx, "storing phaser preset " .. p.ref, function(pv)
            ctx:hold(function()
                local set = {}
                for _, ui in pairs(channels) do
                    set[ui] = true
                    Prog.read(rows, ui)
                end
                pv.free(set, rows)
                Station.check()
                if not Preview.active() then fail("left_preview", "The console left Preview. Nothing was stored.") end
                rows = {}
                for _, item in ipairs(p.items) do
                    SetProgPhaser(channels[item.name], item.value)
                    Prog.read(rows, channels[item.name])
                end
                pv.put(rows)
            end)
            ctx:pause()
            for _, item in ipairs(p.items) do
                rows = {}
                Prog.read(rows, channels[item.name])
                local v = rows[channels[item.name] + (a.relative and Value.RELATIVE or 0)]
                if not v or not v.active or #v.steps ~= #item.value then
                    fail("not_applied", "MA3 did not take the steps for " .. item.name .. ". Nothing was stored.")
                end
                pv.put(rows)
            end
            if presetAt(p) then fail("changed", "Somebody stored preset " .. p.ref .. " in the meantime. Nothing was stored.") end
            ctx:cmd("Store Preset " .. p.ref .. " /Universal /Programmer /Active /NoConfirmation", true)
            ctx:waitFor(0.5, function() local h = presetAt(p) return h and select(2, presetRows(ctx, h)) >= #p.items end)
        end, function() return "Preset " .. p.ref .. " was stored." end)
        local h = presetAt(p)
        if not h then fail("not_applied", "MA3 said OK, but there is no preset " .. p.ref .. ".") end
        if p.name then
            ctx:cmd("Label Preset " .. p.ref .. ' "' .. p.name .. '"', true)
            if not ctx:waitFor(0.5, function() return Obj.name(h) == p.name end) then
                ctx:warn("The preset is called \"" .. tostring(Obj.name(h)) .. "\": MA3 adds a number when the pool has \"" .. p.name .. "\" already.")
            end
        end
        local now, wrong = presetRows(ctx, h), {}
        for _, item in ipairs(p.items) do
            local v = now[item.name .. (a.relative and " relative" or "")]
            local same = v and #v.steps == #item.value and Value.near(v.phase or 0, item.value.phase % 360) and Value.near(v.speed or 1, item.value.speed or 1)
            for i, step in ipairs(same and v.steps or {}) do
                local w = item.value[i]
                same = same and Value.near(step.level, w.relative or w.absolute) and Value.near(step.width or 100, w.width)
                    and Value.near(step.trans or 0, w.trans)
                    and Value.near(step.accel or 0, w.accel) and Value.near(step.decel or 0, w.decel)
            end
            if not same then wrong[#wrong + 1] = item.name end
            now[item.name .. (a.relative and " relative" or "")] = nil
        end
        for name in pairs(now) do wrong[#wrong + 1] = name end
        if #wrong > 0 then
            table.sort(wrong)
            fail("stored_wrong", "MA3 said OK, but preset " .. p.ref .. " does not hold what was asked: " .. table.concat(wrong, ", ")
                .. ". Take it away with ma3_undo_change(\"" .. entry.id .. "\").")
        end
        return h
    end

    operation("phaser.store", "program", "storing the phaser", function(ctx, a)
        Preview.needClean()
        Edit.checkStorePreferences()
        local p = phaserOf(a)
        if presetAt(p) then
            fail("exists", "There is a preset " .. p.ref .. " already. This only makes new ones, so take a free number: ma3_list_presets shows what is there.")
        end
        local out = { preset = p.ref, name = p.name }
        if a.dry_run then
            modelFixture(ctx, p.items)
            out.dry_run, out.attributes = true, #p.items
            return out
        end
        local entry = { summary = "Stored phaser preset " .. p.ref .. (p.name and " " .. p.name or "") }
        local h
        out.change_id = Thing.newPreset(ctx, p.ref, entry, function() h = storePhaser(ctx, p, a, entry) end)
        out.name, out.attributes = Obj.name(h), #p.items
        return out
    end)
end
-- end recipes


-- ---- fixture positions in 3D --------------------------------------------------

-- begin positions
do (function() -- a function of its own: this file has almost 200 locals, and that is the limit
    -- Meters and degrees, in the order of the answers. x goes to the right as the audience sees it, y to the
    -- back and z up. MA3 turns a fixture around x first, then around y, then around z.
    local FIELDS = { { "x", "PosX" }, { "y", "PosY" }, { "z", "PosZ" }, { "rot_x", "RotX" }, { "rot_y", "RotY" }, { "rot_z", "RotZ" } }
    local AXES = "Meters. x: to the right as the audience sees it, y: to the back, z: up. Degrees, 0 is left out: a fixture without rotation hangs and points "
        .. "straight down, rot_x turns its beam to the back (negative: to the audience), rot_z turns it counterclockwise as seen from above."
    local FARTHEST = 1000   -- meters
    local MOST_ROWS = 100   -- fixtures in the answer to a change
    local AIMED = { "XYZ_X", "XYZ_Y", "XYZ_Z", "XYZ_MArker" }
    local FROM_XYZ = " by XYZ values or a MArker now, not by pan and tilt. MA3 works out pan and tilt from the position of the fixture, so "

    local function handle(sf) return GetSubfixture(sf) end

    local function indexOf(h)
        local n = tonumber(Obj.field(h, "SubfixtureIndex"))
        return n and n < 0xFFFFFFFF and math.floor(n) or nil
    end

    local function angle(v)
        if v > 180 or v < -180 then v = (v + 180) % 360 - 180 end
        return math.floor(v * 100 + 0.5) / 100 + 0.0
    end

    -- MA3 keeps a rotation as a quaternion (RotDirect) and works out the three angles from it, with rot_y from
    -- -90 to 90: 0, 120, 0 comes back as 180, 60, 180, and close to 90 rot_x and rot_z are one and the same
    -- turn. So rotations are sent, compared and noted as the quaternion: { x, y, z, w }.
    local function quaternion(at)
        local x, y, z = math.rad(at.rot_x) / 2, math.rad(at.rot_y) / 2, math.rad(at.rot_z) / 2
        local sx, cx, sy, cy, sz, cz = math.sin(x), math.cos(x), math.sin(y), math.cos(y), math.sin(z), math.cos(z)
        return { cz * cy * sx - sz * sy * cx, cz * sy * cx + sz * cy * sx, sz * cy * cx - cz * sy * sx, cz * cy * cx + sz * sy * sx }
    end

    local function written(q)
        local out = {}
        for i = 1, 4 do out[i] = string.format("%.6f", q[i]):gsub(",", ".") .. "" end
        return table.concat(out, ",")
    end

    local function parsed(text)
        local q, size = {}, 0
        for n in tostring(text or ""):gmatch("[^,]+") do q[#q + 1] = tonumber(trim(n)) end
        if #q ~= 4 then return nil end
        for i = 1, 4 do size = size + q[i] ^ 2 end
        if size < 0.5 then return { 0, 0, 0, 1 } end
        for i = 1, 4 do q[i] = q[i] / math.sqrt(size) end
        return q
    end

    -- Whether two quaternions are different turns. Both signs are the same one.
    local function turned(p, q)
        local plus, minus = 0, 0
        for i = 1, 4 do plus, minus = math.max(plus, math.abs(p[i] - q[i])), math.max(minus, math.abs(p[i] + q[i])) end
        return math.min(plus, minus) > 0.00002
    end

    -- { x =, y =, z =, rot_x =, rot_y =, rot_z =, turn = }, or nil for a cell: those have no position of their own.
    local function placeOf(h)
        local out = {}
        for _, f in ipairs(FIELDS) do
            out[f[1]] = tonumber(Obj.text(h, f[2]))
            if not out[f[1]] then return nil end
        end
        out.turn = Obj.text(h, "RotDirect")
        if not parsed(out.turn) then return nil end
        return out
    end

    -- Whether a fixture is somewhere else than "there" says. Only what "there" has counts.
    local function differs(now, there)
        for _, key in ipairs({ "x", "y", "z" }) do if there[key] and math.abs(now[key] - there[key]) > 0.0005 then return true end end
        return there.turn ~= nil and turned(parsed(now.turn), parsed(there.turn))
    end

    local function amount(v, what, limit)
        if type(v) ~= "number" or v ~= v or math.abs(v) > limit then
            fail("bad_argument", what .. " must be a number from -" .. limit .. " to " .. limit .. ". Positions are in meters, rotations in degrees.")
        end
        return v
    end

    local function point(v, what)
        if type(v) ~= "table" or #v ~= 3 then fail("bad_argument", what .. " must be a point [x, y, z] in meters.") end
        return { amount(v[1], "x of " .. what, FARTHEST), amount(v[2], "y of " .. what, FARTHEST), amount(v[3], "z of " .. what, FARTHEST) }
    end

    -- Patch indices of a selection in its order, without a command: the selection of the user stays as it is.
    -- Cells in a group stand for their fixture. "" is every fixture with an ID.
    local function expand(ctx, text)
        local list, set, ids = {}, {}, nil
        local function all()
            if ids then return ids end
            ids = {}
            for sf = 0, Fixture.count() - 1 do
                local h = handle(sf)
                local fid = h and tonumber(Obj.field(h, "fid"))
                if fid then ids[#ids + 1] = { fid = fid, sf = sf } end
                ctx:work(1)
            end
            table.sort(ids, function(a, b) return a.fid < b.fid end)
            return ids
        end
        local function noCells() fail("bad_argument", "A cell has no position of its own. Use the whole fixture, for example 201 and not 201.1.") end
        local function members(group, out)
            for _, e in ipairs(Selection.members(group) or {}) do
                local h = handle(e.sf)
                while h and indexOf(h) and not placeOf(h) do h = Obj.parent(h) end
                out[#out + 1] = h and indexOf(h) or nil
                ctx:work(3)
            end
        end
        local function found(t)
            local out = {}
            if t.kind == "Fixture" and t.range then
                local from, to = t.text:match("^Fixture (%d+) Thru *(%d*)$")
                if not from then noCells() end
                from, to = tonumber(from), tonumber(to) or math.huge
                for _, e in ipairs(all()) do if e.fid >= math.min(from, to) and e.fid <= math.max(from, to) then out[#out + 1] = e.sf end end
                if from > to then for i = 1, #out // 2 do out[i], out[#out + 1 - i] = out[#out + 1 - i], out[i] end end
            elseif t.kind == "Fixture" then
                if t.number and t.number:find(".", 1, true) then noCells() end
                out[1] = t.number and Fixture.find(t.number) or indexOf(Obj.at(t.text))
            elseif t.range then
                local from, to = t.text:match("^Group (%d+) Thru *(%d*)$")
                if not from then fail("bad_argument", "Cannot read \"" .. t.text .. "\" as a range of groups.") end
                from, to = tonumber(from), tonumber(to) or math.huge
                local groups = {}
                for _, g in ipairs(Obj.children(DataPool().Groups)) do
                    local no = Obj.no(g)
                    if no and no >= math.min(from, to) and no <= math.max(from, to) then groups[#groups + 1] = { no = no, h = g } end
                end
                table.sort(groups, function(a, b) if from > to then return a.no > b.no end return a.no < b.no end)
                for _, g in ipairs(groups) do members(g.h, out) end
            else
                members(Obj.at(t.text), out)
            end
            return out
        end
        local function add(sf) if not set[sf] then set[sf], list[#list + 1] = true, sf end end
        if trim(text or "") == "" then
            for _, e in ipairs(all()) do add(e.sf) end
        else
            local terms = Selection.parse(text)
            Selection.verify(terms)
            for _, t in ipairs(terms) do
                local some = found(t)
                if t.op == "-" then
                    local gone, rest = {}, {}
                    for _, sf in ipairs(some) do gone[sf], set[sf] = true, nil end
                    for _, sf in ipairs(list) do if not gone[sf] then rest[#rest + 1] = sf end end
                    list = rest
                else
                    for _, sf in ipairs(some) do add(sf) end
                end
            end
        end
        if #list == 0 then fail("not_found", "\"" .. tostring(text) .. "\" has no fixtures in it.") end
        return list
    end

    -- What a fixture is in: a grouping fixture, a truss or another fixture, or nil.
    local function above(h)
        local p = Obj.parent(h)
        return p and indexOf(p) and placeOf(p) and p or nil
    end

    -- Where a fixture is on the stage: MA3 turns and moves everything in a grouping fixture together with it.
    -- The second result tells whether that is somewhere else than its own values say.
    local function onStage(h)
        local at = placeOf(h)
        local p, x, y, z, moved, depth = above(h), at.x, at.y, at.z, false, 0
        while p and depth < 8 do
            local q = placeOf(p)
            local function turn(a, b, degrees)
                local r = math.rad(degrees)
                return a * math.cos(r) - b * math.sin(r), a * math.sin(r) + b * math.cos(r)
            end
            y, z = turn(y, z, q.rot_x)
            z, x = turn(z, x, q.rot_y)
            x, y = turn(x, y, q.rot_z)
            x, y, z = x + q.x, y + q.y, z + q.z
            for _, f in ipairs(FIELDS) do moved = moved or q[f[1]] ~= 0 end
            p, depth = above(p), depth + 1
        end
        return { x = round(x), y = round(y), z = round(z) }, moved
    end

    local function short(at)
        local out = {}
        for _, f in ipairs(FIELDS) do if #f[1] == 1 or at[f[1]] ~= 0 then out[f[1]] = at[f[1]] end end
        return out
    end

    -- Labels in the order of the patch: "1, 2, 3 and 9 more"
    local function some(ctx, sfs)
        local out = {}
        for i = 1, math.min(#sfs, 10) do out[i] = tostring(Fixture.label(Fixture.info(ctx, sfs[i]))) end
        return table.concat(out, ", ") .. (#sfs > 10 and " and " .. #sfs - 10 .. " more" or "")
    end

    -- Moving a fixture only changes its picture in 3D, with one exception. With XYZ values MA3 works out pan and
    -- tilt from where the fixture is, so the real one turns. Returns a sentence when that would happen now, or nil.
    local function effectOf(ctx, set)
        local indices, marker, out = {}, false, {}
        for _, name in ipairs(AIMED) do
            local ok, i = pcall(function() return (GetAttributeIndex(name)) end)
            if ok and i then indices[#indices + 1] = { name = name, i = i } end
        end
        local function active(sf, only)
            for _, a in ipairs(indices) do
                local ui = (not only or a.name == only) and Channel.of(sf, a.i)
                if ui and (Channel.source(ui) or Channel.source(ui + Value.RELATIVE)) then return true end
            end
            return false
        end
        local moved = Fixture.family(ctx, set)
        for _, sf in ipairs(sortedKeys(moved)) do
            local h = handle(sf)
            marker = marker or h and Obj.text(h, "IDType") == "MArker"
            if active(sf) then out[#out + 1] = sf end
            ctx:work(4)
        end
        if marker then -- whatever points at it goes along
            for sf = 0, Fixture.count() - 1 do
                if not moved[sf] and active(sf, "XYZ_MArker") then out[#out + 1] = sf end
                ctx:work(2)
            end
        end
        if #out == 0 then return nil end
        return "Fixture " .. some(ctx, out) .. (#out == 1 and " is aimed" or " are aimed") .. FROM_XYZ
            .. (#out == 1 and "the real fixture would turn" or "the real fixtures would turn")
    end

    -- Sends what is needed and reads it back: one step for Oops, one line in the change log.
    --   items: list of { address =, h =, to = { x =, y =, z =, turn = } }, with only what changes
    local PROPERTIES = { { "x", "PosX" }, { "y", "PosY" }, { "z", "PosZ" }, { "turn", "RotDirect" } }
    --   check: looks once more, right before the first command, whether something speaks against it
    local function move(ctx, summary, items, undoOf, check)
        local entry = { kind = "positions", summary = summary, undo_of = undoOf, items = Json.array({}) }
        local function only(at, to)
            local out = {}
            for _, p in ipairs(PROPERTIES) do if to[p[1]] then out[p[1]] = at[p[1]] end end
            return out
        end
        for i, item in ipairs(items) do
            entry.items[i] = { address = item.address, name = Obj.name(item.h), before = only(placeOf(item.h), item.to) }
        end
        ctx.summary = summary
        -- All of it in one frame, so that nobody can open the patch or start a cue in between.
        return ctx:hold(function()
            local open = Thing.patchOpen()
            if open then fail("busy", open) end
            check()
            for i, item in ipairs(items) do
                if indexOf(item.h) == nil or differs(placeOf(item.h), entry.items[i].before) then
                    fail("changed", "Somebody moved " .. item.address .. " just now, while I was preparing this. Nothing was changed.", { retry_safe = true })
                end
            end
            local _, id = Thing.change(ctx, entry, function()
                for i, item in ipairs(items) do
                    for _, p in ipairs(PROPERTIES) do
                        local v = item.to[p[1]]
                        if v then
                            ctx:cmd("Set " .. item.address .. ' Property "' .. p[2] .. '" "' .. (p[1] == "turn" and v or plain(v)) .. '"', true)
                            local now = placeOf(item.h)
                            entry.items[i].after = only(now, item.to)
                            if differs(now, { [p[1]] = v }) then
                                fail("not_applied", "MA3 said OK, but " .. p[2] .. " of " .. item.address .. " is \"" .. tostring(now[p[1]])
                                    .. "\" and not \"" .. tostring(v) .. "\".")
                            end
                        end
                    end
                    ctx:work(20)
                end
            end)
            return id
        end)
    end

    -- Moves fixtures.   plans: list of { sf =, to = { x =, rot_z =, ... } }
    local function apply(ctx, a, summary, plans)
        local items, rows, set, more = {}, Json.array({}), {}, {}
        for _, plan in ipairs(plans) do
            local f, h = Fixture.info(ctx, plan.sf), handle(plan.sf)
            local now = h and placeOf(h)
            if not now then fail("unreadable", "Fixture " .. tostring(Fixture.label(f)) .. " has no position in the patch.") end
            -- The number of what has no ID leads to another object in MA3, see Handle:ToAddr.
            local address = f.fid and "Fixture " .. f.fid or f.cid and f.address
            local there = address and not address:find(".", 1, true) and Obj.at(address)
            if not there or indexOf(there) ~= plan.sf then
                fail("bad_argument", "\"" .. tostring(f.name) .. "\" has no ID in the patch, so it cannot be moved here.")
            end
            local up = h
            for _ = 1, 8 do
                if up and Obj.locked(up) then fail("object_locked", "\"" .. tostring(Obj.name(up)) .. "\" is locked in the patch, so nothing was moved.") end
                up = up and Obj.parent(up)
            end
            local to, wanted = {}, {}
            for _, field in ipairs(FIELDS) do
                local key = field[1]
                local v = plan.to[key]
                if not v then wanted[key] = now[key]
                elseif #key == 1 then
                    v = amount(round(a.relative and now[key] + v or v), key .. " of fixture " .. tostring(Fixture.label(f)), FARTHEST) + 0.0
                    wanted[key] = math.abs(v - now[key]) > 0.0005 and v or now[key]
                    if wanted[key] ~= now[key] then to[key] = v end
                else
                    wanted[key], to.turn = angle(a.relative and now[key] + v or v), true
                end
            end
            if to.turn then
                local turn = quaternion(wanted)
                to.turn = turned(turn, parsed(now.turn)) and written(turn) or nil
                if not to.turn then wanted.rot_x, wanted.rot_y, wanted.rot_z = now.rot_x, now.rot_y, now.rot_z end
            end
            if next(to) then
                items[#items + 1] = { address = address, h = h, to = to, was = now, wanted = wanted }
                set[plan.sf] = true
            end
            local parent = above(h)
            local _, elsewhere = onStage(h)
            if parent and elsewhere then more[Obj.name(parent) or "?"] = true end
            if (tonumber(Obj.text(h, "MultipatchCount")) or 0) > 0 then
                ctx:warn("Fixture " .. tostring(Fixture.label(f)) .. " has multipatch fixtures. They have positions of their own, which this does not change.")
            end
            ctx:work(20)
        end
        for _, name in ipairs(sortedKeys(more)) do
            ctx:warn("\"" .. name .. "\" is moved or turned itself. The positions of the fixtures in it are relative to it. "
                .. "on_stage in ma3_get_positions tells where they are.")
        end
        local function row(i, was, now)
            if i > MOST_ROWS then return end
            local before, after = {}, {}
            for _, f in ipairs(FIELDS) do if math.abs(was[f[1]] - now[f[1]]) > 0.0005 then before[f[1]], after[f[1]] = was[f[1]], now[f[1]] end end
            rows[i] = { fixture = Fixture.label(Fixture.info(ctx, indexOf(items[i].h))), was = before, now = after }
        end
        for i, item in ipairs(items) do row(i, item.was, item.wanted) end
        local out = { moved = #items, unchanged = #plans - #items, fixtures_moved = rows, not_listed = #items > #rows and #items - #rows or nil }
        if #items == 0 then
            out.note = "All of them are there already, so nothing was changed."
            return out
        end
        local along = countKeys(Fixture.family(ctx, set)) - countKeys(set)
        if along > 0 then out.fixtures_or_cells_in_them = along end
        local effect, open = effectOf(ctx, set), Thing.patchOpen()
        if a.dry_run then
            out.dry_run, out.summary, out.would_stop = true, summary, open
            if a.allow_live then out.live_effect = effect else out.would_stop = open or effect end
            return out
        end
        if open then fail("busy", open) end
        Stage.permit(ctx, effect, a.allow_live)
        out.change_id = move(ctx, summary, items, nil, function() if not a.allow_live then Stage.stopIfLive(effectOf(ctx, set)) end end)
        for i, item in ipairs(items) do row(i, item.was, placeOf(item.h)) end
        return out
    end

    Thing.undo.positions = function(ctx, change, a)
        local items, does, newer, set = {}, Json.array({}), {}, {}
        for _, item in ipairs(change.items or {}) do
            local h = item.after and Obj.at(item.address)
            local now = h and placeOf(h)
            if item.after and not now then
                newer[#newer + 1] = item.address .. " does not exist any more"
            elseif item.after and differs(now, item.before) then
                if differs(now, item.after) then newer[#newer + 1] = item.address .. " was moved" end
                items[#items + 1] = { address = item.address, h = h, to = item.before }
                set[indexOf(h)] = true
                local text = {}
                for _, key in ipairs({ "x", "y", "z" }) do if item.before[key] then text[#text + 1] = key .. " " .. plain(item.before[key]) end end
                if item.before.turn then text[#text + 1] = "its old rotation" end
                does[#does + 1] = "put " .. item.address .. " back to " .. table.concat(text, ", ")
            end
            ctx:work(5)
        end
        local problem = #newer > 0 and "Somebody changed the same things since then: " .. table.concat(newer, "; ")
            .. ". Nothing was undone. To lose the newer values, use override=True." or nil
        local effect, open = effectOf(ctx, set), Thing.patchOpen()
        if a.dry_run then return { dry_run = true, summary = change.summary, does = does, would_stop = open or not a.override and problem or not a.allow_live and effect or nil, live_effect = effect } end
        if open then fail("busy", open) end
        if problem and not a.override then fail("changed", problem) end
        if #items == 0 then Thing.nothingLeft(problem) end
        Stage.permit(ctx, effect, a.allow_live)
        return { undone = change.id, summary = change.summary, does = does, change_id = move(ctx, undoneText(change.summary), items, change.id,
            function() if not a.allow_live then Stage.stopIfLive(effectOf(ctx, set)) end end) }
    end

    operation("pos.get", "read", "the query", function(ctx, a)
        local out = { positions = Json.array({}), axes = AXES }
        local types, inside, none, low, high = {}, {}, Json.array({}), {}, {}
        for _, sf in ipairs(expand(ctx, a.fixtures)) do
            local f, h = Fixture.info(ctx, sf), handle(sf)
            local at = placeOf(h)
            if at then
                local label, stage, elsewhere = Fixture.label(f), onStage(h)
                local row = short(at)
                row.fixture, row.name, row.on_stage = label, f.name, elsewhere and stage or nil
                out.positions[#out.positions + 1] = row
                local kind = Obj.name(Obj.field(h, "FixtureType")) or "?"
                types[kind] = types[kind] or Json.array({})
                table.insert(types[kind], label)
                local p = above(h)
                if p then
                    local key = indexOf(p)
                    if not inside[key] then
                        inside[key] = short(placeOf(p))
                        inside[key].name, inside[key].fid, inside[key].fixtures = Obj.name(p), tonumber(Obj.field(p, "fid")), Json.array({})
                    end
                    table.insert(inside[key].fixtures, label)
                end
                if stage.x == 0 and stage.y == 0 and stage.z == 0 then
                    none[#none + 1] = label
                else
                    for _, key in ipairs({ "x", "y", "z" }) do
                        low[key], high[key] = math.min(low[key] or stage[key], stage[key]), math.max(high[key] or stage[key], stage[key])
                    end
                end
                if (tonumber(Obj.text(h, "MultipatchCount")) or 0) > 0 then
                    ctx:warn("Fixture " .. tostring(label) .. " has multipatch fixtures. They have positions of their own, which are not listed here.")
                end
            end
            ctx:work(20)
        end
        out.count, out.types = #out.positions, Json.array({})
        for _, kind in ipairs(sortedKeys(types)) do table.insert(out.types, { type = kind, fixtures = types[kind] }) end
        if next(inside) then
            out.relative_to = Json.array({})
            for _, key in ipairs(sortedKeys(inside)) do table.insert(out.relative_to, inside[key]) end
        end
        if #none > 0 then out.no_position_yet = { count = #none, fixtures = none } end
        if low.x then out.lowest, out.highest = low, high end
        return out
    end)

    operation("pos.set", "program", "moving the fixtures", function(ctx, a)
        if type(a.items) ~= "table" or #a.items == 0 then fail("bad_argument", "Say which fixtures go where.") end
        local plans, seen, texts = {}, {}, {}
        for _, item in ipairs(a.items) do
            local to = {}
            for _, field in ipairs(FIELDS) do
                local key = field[1]
                if item[key] ~= nil then to[key] = amount(item[key], key, key:sub(1, 3) == "rot" and 3600 or FARTHEST) end
            end
            if not next(to) then
                fail("bad_argument", "For \"" .. tostring(item.fixtures) .. "\" there is no value. Give at least one of x, y, z, rot_x, rot_y and rot_z.")
            end
            if trim(item.fixtures or "") == "" then fail("bad_argument", "Say which fixtures go there.") end
            for _, sf in ipairs(expand(ctx, item.fixtures)) do
                if seen[sf] then fail("bad_argument", "Fixture " .. tostring(Fixture.label(Fixture.info(ctx, sf))) .. " is in more than one of the items.") end
                seen[sf] = true
                plans[#plans + 1] = { sf = sf, to = to }
            end
            texts[#texts + 1] = trim(item.fixtures)
        end
        if a.relative then
            for _, plan in ipairs(plans) do
                for _, up in ipairs(Fixture.info(ctx, plan.sf).above) do
                    if seen[up] then
                        fail("bad_argument", "Fixture " .. tostring(Fixture.label(Fixture.info(ctx, plan.sf))) .. " is inside of fixture "
                            .. tostring(Fixture.label(Fixture.info(ctx, up))) .. " and moves along with it. Move only one of them by an amount.")
                    end
                end
            end
        end
        local text = table.concat(texts, " + ")
        if #text > 80 then text = #plans .. " fixtures" else text = "Fixture " .. text end
        return apply(ctx, a, (a.relative and "Moved " or "Placed ") .. (text:gsub("^Fixture ([Ff]ixture )", "%1"):gsub("^Fixture ([Gg]roup )", "%1")), plans)
    end)

    -- Where the fixtures of a shape go: function(a, n) that returns a list of { x =, y =, z = }, and the
    -- arguments that it takes.
    local SHAPES = {}

    SHAPES.line = { { start = true, ["end"] = true }, function(a, n)
        local from, to, out = point(a.start, "start"), point(a["end"], "end"), {}
        for i = 1, n do
            local part = n == 1 and 0.5 or (i - 1) / (n - 1)
            out[i] = { x = from[1] + (to[1] - from[1]) * part, y = from[2] + (to[2] - from[2]) * part, z = from[3] + (to[3] - from[3]) * part }
        end
        return out
    end }

    SHAPES.grid = { { center = true, columns = true, spacing = true, upright = true }, function(a, n)
        local center, columns = point(a.center, "center"), math.min(integer(a.columns, "columns", 1, 10000), n)
        if type(a.spacing) ~= "table" or #a.spacing ~= 2 then
            fail("bad_argument", "spacing must be two distances in meters: [between columns, between rows].")
        end
        local wide, deep = amount(a.spacing[1], "The distance between columns", FARTHEST), amount(a.spacing[2], "The distance between rows", FARTHEST)
        local rows, out = math.ceil(n / columns), {}
        for i = 1, n do
            local side, row = ((i - 1) % columns - (columns - 1) / 2) * wide, ((i - 1) // columns - (rows - 1) / 2) * deep
            out[i] = { x = center[1] + side, y = center[2] + (a.upright and 0 or row), z = center[3] - (a.upright and row or 0) }
        end
        return out
    end }

    SHAPES.circle = { { center = true, radius = true, from_angle = true, to_angle = true, upright = true, turn_to_center = true }, function(a, n)
        local center, radius = point(a.center, "center"), amount(a.radius, "radius", FARTHEST)
        if radius <= 0 then fail("bad_argument", "radius must be more than 0.") end
        local from, to = amount(a.from_angle or 0, "from_angle", 720), amount(a.to_angle or 360, "to_angle", 720)
        if math.abs(to - from) > 360 then fail("bad_argument", "From from_angle to to_angle can be 360 degrees at most.") end
        local steps, out = math.abs(to - from) == 360 and n or math.max(n - 1, 1), {} -- a full circle ends where it starts
        for i = 1, n do
            local degrees = from + (to - from) * (i - 1) / steps
            local side, up = radius * math.cos(math.rad(degrees)), radius * math.sin(math.rad(degrees))
            out[i] = { x = center[1] + side, y = center[2] + (a.upright and 0 or up), z = center[3] + (a.upright and up or 0) }
            if a.turn_to_center and a.upright then out[i].rot_x, out[i].rot_y, out[i].rot_z = 0, 90 - degrees, 0
            elseif a.turn_to_center then out[i].rot_z = degrees + 90 end
        end
        return out
    end }

    operation("pos.arrange", "program", "arranging the fixtures", function(ctx, a)
        local shape = SHAPES[a.shape]
        if not shape then fail("bad_argument", "shape must be line, grid or circle.") end
        for _, key in ipairs({ "start", "end", "center", "columns", "spacing", "radius", "from_angle", "to_angle", "upright", "turn_to_center" }) do
            if a[key] and not shape[1][key] then fail("bad_argument", key .. " has no meaning for a " .. a.shape .. ".") end
        end
        if trim(a.fixtures or "") == "" then fail("bad_argument", "Say which fixtures to arrange.") end
        local list, turned, plans = expand(ctx, a.fixtures), {}, {}
        for _, key in ipairs({ "rot_x", "rot_y", "rot_z" }) do turned[key] = a[key] ~= nil and amount(a[key], key, 3600) or nil end
        local places = shape[2](a, #list)
        for key in pairs(turned) do
            if places[1][key] then fail("bad_argument", "turn_to_center sets " .. key .. " already. Leave one of them out.") end
        end
        for i, sf in ipairs(list) do
            for key, v in pairs(turned) do places[i][key] = v end
            plans[i] = { sf = sf, to = places[i] }
        end
        local summary = "Arranged " .. #list .. (#list == 1 and " fixture" or " fixtures") .. " as a " .. a.shape
        return apply(ctx, { dry_run = a.dry_run, allow_live = a.allow_live }, summary, plans)
    end)
end)() end
-- end positions


-- ---- the patch: existing fixtures ---------------------------------------------

-- begin patch
do
    local function patch() -- in a function of its own, because the file has nearly 200 locals already
        local UNIVERSES, CHANNELS, BREAKS = 1024, 512, 8

        -- What can be changed about a fixture besides its addresses. flag: yes or no; output: it changes what
        -- goes out as DMX, so it needs the setup permission.
        local FIELDS = {
            name = { prop = "Name", text = true }, note = { prop = "Note", text = true },
            dmx_invert_pan = { prop = "DMXInvertPan", flag = true, output = true }, dmx_invert_tilt = { prop = "DMXInvertTilt", flag = true, output = true },
            offset_pan = { prop = "OffsetPan", output = true }, offset_tilt = { prop = "OffsetTilt", output = true },
            encoder_invert_pan = { prop = "EncInvertPan", flag = true }, encoder_invert_tilt = { prop = "EncInvertTilt", flag = true },
            invert_3d_pan = { prop = "Invert3DPan", flag = true }, invert_3d_tilt = { prop = "Invert3DTilt", flag = true },
        }
        local BY_PROP = {}
        for key, f in pairs(FIELDS) do f.key, BY_PROP[f.prop] = key, f end
        for i = 1, BREAKS do BY_PROP["Break" .. i] = { prop = "Break" .. i, key = "address", address = i, output = true } end

        -- An address as one number: 1.001 is 0, 2.001 is 512.
        local function absolute(text)
            local universe, address = tostring(text):match("^(%d+)%.(%d+)$")
            universe, address = tonumber(universe), tonumber(address)
            if not universe or universe < 1 or universe > UNIVERSES or address < 1 or address > CHANNELS then return nil end
            return math.floor((universe - 1) * CHANNELS + address - 1)
        end

        local function written(at) return string.format("%d.%03d", at // CHANNELS + 1, at % CHANNELS + 1) end

        -- A property as plain data: an address "1.001" or "", true or false, a number, or a text.
        local function readNow(h, prop)
            local f = BY_PROP[prop]
            if f.address or f.text then return Obj.text(h, prop) or "" end
            local v = Obj.get(h, prop)
            if f.flag then return v == true end
            return tonumber(v) or 0
        end

        local function same(a, b)
            if type(a) == "number" and type(b) == "number" then return math.abs(a - b) <= 0.006 end
            return a == b
        end

        -- What each break of a mode needs: { { first = 0, last = 53 } }, empty when it has no DMX channels.
        local function footprint(ctx, h)
            local mode = Obj.field(h, "ModeDirect")
            if not Obj.is(mode) then return {} end
            ctx.footprints = ctx.footprints or {}
            local key = Obj.addr(mode)
            local out = key and ctx.footprints[key]
            if not out then
                out = {}
                local list = {}
                for n in (Obj.text(mode, "DMXFootprint") or ""):gmatch("%-?%d+") do list[#list + 1] = tonumber(n) end
                for i = 1, BREAKS do
                    local first, last = list[2 * i - 1], list[2 * i]
                    if first and last and first >= 0 and last >= first then out[i] = { first = first, last = last } end
                end
                if key then ctx.footprints[key] = out end
            end
            return out
        end

        -- The whole patch, without the cells: { sf, h, fid, address, label, name, breaks, at = { [1] = 0 } }
        --   breaks: see footprint;  at: the address of each break, nil for none
        local function readPatch(ctx)
            local rows, byFid = {}, {}
            for sf = 0, Fixture.count() - 1 do
                local ok, h = pcall(function() return GetSubfixture(sf) end)
                if ok and h and Obj.class(h) == "Fixture" then
                    local okA, address = pcall(function() return h:ToAddr() end)
                    address = okA and address and trim(address) or ""
                    local r = { sf = sf, h = h, fid = tonumber(Obj.field(h, "fid")), name = Obj.name(h), breaks = footprint(ctx, h), at = {} }
                    -- Only an ID leads back to the fixture. "Stage 1.2.39", for one without an ID, is another one.
                    r.address = r.fid and "Fixture " .. r.fid or address:match("^%a+ %d+$")
                    r.label = r.fid or r.address or r.name or ("patch index " .. sf)
                    for i in pairs(r.breaks) do r.at[i] = absolute(Obj.text(h, "Break" .. i) or "") end
                    rows[#rows + 1] = r
                    if r.fid then byFid[r.fid] = r end
                end
                ctx:work(3)
            end
            return rows, byFid
        end

        local function called(r) return (r.fid and "fixture " or "") .. tostring(r.label) .. (r.name and " (" .. r.name .. ")" or "") end

        -- Every range of addresses in use, in order: { from, to, row, part }.   at: other addresses, by row
        local function spans(ctx, rows, at)
            local out = {}
            for _, r in ipairs(rows) do
                for i, from in pairs(at and at[r] or r.at) do
                    local b = r.breaks[i]
                    if from then out[#out + 1] = { from = from + b.first, to = from + b.last, row = r, part = i } end
                end
                ctx:work(1)
            end
            table.sort(out, function(a, b)
                if a.from ~= b.from then return a.from < b.from end
                if a.row.sf ~= b.row.sf then return a.row.sf < b.row.sf end
                return a.part < b.part
            end)
            return out
        end

        -- Pairs that use the same addresses: { a, b, from, to }.   counts(span): only pairs with one of these
        local function overlaps(ctx, list, counts)
            local out, open = {}, {}
            for _, s in ipairs(list) do
                local still = {}
                for _, o in ipairs(open) do
                    if o.to >= s.from then
                        still[#still + 1] = o
                        if not counts or counts(o) or counts(s) then out[#out + 1] = { a = o, b = s, from = s.from, to = math.min(o.to, s.to) } end
                    end
                    ctx:work(1)
                end
                still[#still + 1], open = s, still
            end
            return out
        end

        local function range(from, to) return from == to and written(from) or written(from) .. " to " .. written(to) end

        -- The fixtures of a selection in its order, without selecting anything.
        local function resolve(ctx, text, rows, byFid)
            local list, place = {}, {}
            local function add(r, op)
                if op == "-" then place[r] = nil elseif not place[r] then list[#list + 1], place[r] = r, true end
            end
            local function each(from, to, what, op, find)
                from, to = tonumber(from), tonumber(to)
                local found = {}
                for _, r in ipairs(rows) do
                    local n = find(r)
                    if n and n >= math.min(from, to or math.huge) and n <= math.max(from, to or math.huge) then found[#found + 1] = { n = n, r = r } end
                end
                if #found == 0 then fail("not_found", what .. " does not exist.") end
                table.sort(found, function(a, b) if to and to < from then return a.n > b.n end return a.n < b.n end)
                for _, f in ipairs(found) do add(f.r, op) end
            end
            local function group(h, what, op)
                local data = h and Selection.members(h)
                if not data then fail(h and "unreadable" or "not_found", what .. (h and " cannot be read." or " does not exist.")) end
                local bySf = {}
                for _, r in ipairs(rows) do bySf[r.sf] = r end
                for _, s in ipairs(data) do
                    local r = bySf[s.sf]
                    if r then add(r, op) elseif op == "+" then
                        fail("bad_argument", what .. " contains cells of a fixture. Only a whole fixture has an address, so name the fixtures.")
                    end
                    ctx:work(1)
                end
            end

            local first, last = trim(text or ""):match("^[Mm]ulti[Pp]atch +(%d+) *(.*)$")
            if first then
                last = last == "" and first or last:match("^[Tt][Hh][Rr][Uu] +(%d+)$")
                if not last then fail("bad_argument", "Cannot read \"" .. text .. "\". Write for example Multipatch 1 Thru 4.") end
                each(first, last, "Multipatch " .. first, "+", function(r) return tonumber((r.address or ""):match("^Multipatch (%d+)$")) end)
                return list
            end
            for _, t in ipairs(Selection.parse(text)) do
                local from, to = t.text:match("^%a+ ([%d%.]+) Thru *([%d%.]*)$")
                from = from or t.number
                if t.kind == "Fixture" and from then
                    if (from .. (to or "")):find(".", 1, true) then
                        fail("bad_argument", t.text .. ": a cell has no address of its own. Name the whole fixture.")
                    end
                    if to == "" then to = nil elseif not t.range then to = from end
                    each(from, to, t.text, t.op, function(r) return r.fid end)
                elseif t.kind == "Fixture" then
                    local name, any = t.text:match('"(.*)"'), false
                    for _, r in ipairs(rows) do if r.name == name then add(r, t.op) any = true end end
                    if not any then fail("not_found", t.text .. " does not exist.") end
                elseif t.range then
                    local any
                    for _, h in ipairs(Obj.children(DataPool().Groups)) do
                        local no = Obj.no(h)
                        if no and no >= tonumber(from) and no <= (tonumber(to) or math.huge) then group(h, "Group " .. no, t.op) any = true end
                    end
                    if not any then fail("not_found", t.text .. " does not exist.") end
                else
                    group(Obj.at(t.text), t.text, t.op)
                end
            end
            local out = {}
            for _, r in ipairs(list) do if place[r] then out[#out + 1] = r end end
            if #out == 0 then fail("not_found", "\"" .. tostring(text) .. "\" contains no fixtures.") end
            return out
        end

        -- Whether something is playing or set on this fixture now, so that a change of its DMX shows on stage.
        local function active(ctx, r)
            local main = Obj.get(r.h, "MultipatchMain")
            local sf = Obj.is(main) and tonumber(Obj.field(main, "SubfixtureIndex")) or r.sf
            for i in pairs(Fixture.family(ctx, { [sf] = true })) do
                for _, ui in ipairs(Channel.list(ctx, i)) do
                    if Channel.source(ui) or Channel.source(ui + Value.RELATIVE) then return true end
                    ctx:work(2)
                end
            end
            return false
        end

        -- ---- reading ----

        local function rowOut(r)
            local h, out = r.h, { fixture = r.label, name = r.name, note = Obj.text(r.h, "Note") }
            local kind, layer, class = Obj.field(h, "FixtureType"), Obj.field(h, "Layer"), Obj.field(h, "Class")
            out.type, out.mode = Obj.is(kind) and Obj.name(kind) or nil, (Obj.text(h, "Mode") or ""):gsub("^%d+ +", "")
            out.layer, out.class = Obj.is(layer) and Obj.name(layer) or nil, Obj.is(class) and Obj.name(class) or nil
            local texts, sizes = {}, Json.array({})
            for i = 1, BREAKS do
                local b = r.breaks[i]
                if b then
                    texts[#texts + 1] = r.at[i] and written(r.at[i]) or "none"
                    sizes[#sizes + 1] = b.last + 1
                end
            end
            if #texts > 0 then out.address, out.channels = table.concat(texts, ","), #sizes == 1 and sizes[1] or sizes end
            for key, f in pairs(FIELDS) do
                if not f.text then
                    local v = readNow(h, f.prop)
                    if v ~= false and v ~= 0 then out[key] = v end
                end
            end
            if out.note == "" then out.note = nil end
            local main = Obj.get(h, "MultipatchMain")
            if Obj.is(main) then out.multipatch_of = tonumber(Obj.field(main, "fid")) or Obj.name(main) end
            return out
        end

        local function conflictsOut(list)
            local out = Json.array({})
            for i, c in ipairs(list) do
                if i > 100 then break end
                out[i] = { addresses = range(c.from, c.to), fixtures = Json.array({ tostring(c.a.row.label), tostring(c.b.row.label) }) }
            end
            return out
        end

        -- Which addresses of a universe are used, and which are free.
        local function universeOut(ctx, list, universe)
            local first, used, free, count = (universe - 1) * CHANNELS, Json.array({}), Json.array({}), 0
            local last, next = first + CHANNELS - 1, first
            for _, s in ipairs(list) do
                if s.to >= first and s.from <= last then
                    local from, to = math.max(s.from, first), math.min(s.to, last)
                    used[#used + 1] = { addresses = range(from, to), fixture = s.row.label, name = s.row.name }
                    if from > next then free[#free + 1] = range(next, from - 1) end
                    count = count + math.max(0, to - math.max(next, from) + 1)
                    next = math.max(next, to + 1)
                    ctx:work(2)
                end
            end
            ctx:work(5)
            if next <= last then free[#free + 1] = range(next, last) end
            return { universe = universe, used = used, free = free, used_channels = count, free_channels = CHANNELS - count }
        end

        operation("patch.read", "read", "the query", function(ctx, a)
            local rows, byFid = readPatch(ctx)
            local list = spans(ctx, rows)
            local text = trim(a.fixtures or "")
            local out = {}
            if a.universe then
                out = universeOut(ctx, list, integer(a.universe, "The universe", 1, UNIVERSES))
                local first = (out.universe - 1) * CHANNELS
                out.conflicts = conflictsOut(overlaps(ctx, list, function(s) return s.to >= first and s.from < first + CHANNELS end))
            end
            if text ~= "" then
                local wanted, chosen = resolve(ctx, text, rows, byFid), {}
                if #wanted > 500 then fail("bad_argument", "These are " .. #wanted .. " fixtures. Ask for at most 500 at once.") end
                out.patched = Json.array({})
                for i, r in ipairs(wanted) do
                    out.patched[i], chosen[r] = rowOut(r), true
                    ctx:work(10)
                end
                out.conflicts = conflictsOut(overlaps(ctx, list, function(s) return chosen[s.row] end))
            elseif not a.universe then
                local seen, unpatched = {}, Json.array({})
                out.universes = Json.array({})
                for _, s in ipairs(list) do
                    for universe = s.from // CHANNELS + 1, math.min(s.to // CHANNELS + 1, UNIVERSES) do
                        if not seen[universe] then
                            local u = universeOut(ctx, list, universe)
                            seen[universe] = true
                            table.insert(out.universes, { universe = universe, fixtures = #u.used, used_channels = u.used_channels, free_channels = u.free_channels })
                        end
                    end
                end
                for _, r in ipairs(rows) do
                    if next(r.breaks) and not next(r.at) then unpatched[#unpatched + 1] = r.label end
                end
                out.unpatched, out.conflicts = unpatched, conflictsOut(overlaps(ctx, list))
            end
            if Thing.patchOpen() then ctx:warn("Somebody has the patch menu open. What they changed there is not in this answer yet.") end
            return out
        end)

        -- ---- addresses for several fixtures ----

        -- Puts fixtures one after the other from an address on. MA3 would let one go on in the next universe,
        -- where no fixture can follow, so it starts there instead.   sizes: { { first, last }, ... }
        -- Returns the address of each, or nil when the universes are used up.
        local function inARow(sizes, from)
            local out, at = {}, from
            for i, b in ipairs(sizes) do
                if at // CHANNELS ~= (at + b.last) // CHANNELS then at = (at // CHANNELS + 1) * CHANNELS end
                if at + b.last >= UNIVERSES * CHANNELS then return nil end
                out[i], at = at, at + b.last + 1
            end
            return out
        end

        operation("patch.find", "read", "the search", function(ctx, a)
            local rows, byFid = readPatch(ctx)
            local sizes, own = {}, {}
            if trim(a.fixtures or "") ~= "" then
                for i, r in ipairs(resolve(ctx, a.fixtures, rows, byFid)) do
                    sizes[i], own[r] = r.breaks[1] or fail("bad_argument", called(r) .. " has no DMX channels."), true
                end
            else
                local channels = integer(a.channels, "The number of channels", 1, CHANNELS)
                for i = 1, integer(a.amount, "The amount", 1, 2000, 1) do sizes[i] = { first = 0, last = channels - 1 } end
            end
            local used = {}
            for _, s in ipairs(spans(ctx, rows)) do
                if not own[s.row] then for at = s.from, s.to do used[at] = true end end
                ctx:work(3)
            end
            local from = (integer(a.universe, "The universe", 1, UNIVERSES, 1) - 1) * CHANNELS
            while true do
                local places, taken = inARow(sizes, from), nil
                if not places then
                    fail("not_found", "There is no free space for " .. #sizes .. (#sizes == 1 and " fixture" or " fixtures one after the other") .. " from there on.")
                end
                for i, at in ipairs(places) do
                    for c = at + sizes[i].last, at + sizes[i].first, -1 do if used[c] then taken = c break end end
                    ctx:work(1)
                    if taken then break end
                end
                if not taken then
                    local out = Json.array({})
                    for i, at in ipairs(places) do out[i] = written(at) end
                    return { address = out[1], addresses = out, last_channel = written(places[#places] + sizes[#sizes].last) }
                end
                from = taken + 1
            end
        end)

        -- ---- changing ----

        -- Carries out a list of { row =, before = { Break1 = "1.001" }, after = { ... } }: the checks, the
        -- commands and the change log. For edits and undos.
        --   problems: what speaks against it already, "code" and text
        local function carryOut(ctx, a, rows, items, summary, more, problems)
            local moved, output, at = {}, {}, {}
            for _, it in ipairs(items) do
                for prop, v in pairs(it.after) do
                    local f = BY_PROP[prop]
                    if f.address then
                        at[it.row] = at[it.row] or setmetatable({}, { __index = it.row.at })
                        moved[it.row] = moved[it.row] or {}
                        moved[it.row][f.address] = true
                        at[it.row][f.address] = v ~= "" and absolute(v) or false
                    end
                    if f.output then output[it.row] = true end
                end
            end
            for r, new in pairs(at) do -- pairs() has to see what stays as well
                local full = {}
                for i in pairs(r.breaks) do full[i] = new[i] or nil end
                at[r] = full
            end
            local setup = next(output) ~= nil
            if setup and not a.dry_run then Setup.require(ctx, "changing the patch") end

            local stop, texts = problems or {}, {}
            local open = Thing.patchOpen()
            if open then table.insert(stop, 1, { "busy", open, always = true }) end
            local hits = next(moved) and overlaps(ctx, spans(ctx, rows, at), function(s) return moved[s.row] and moved[s.row][s.part] end) or {}
            for i, c in ipairs(hits) do
                local first, second = c.a, c.b
                if not (moved[first.row] and moved[first.row][first.part]) then first, second = second, first end
                if i <= 10 then texts[i] = called(first.row) .. " and " .. called(second.row) .. " would both use " .. range(c.from, c.to) end
                output[c.a.row], output[c.b.row] = true, true
            end
            if #hits > 0 then
                stop[#stop + 1] = { "occupied", "Addresses are taken: " .. table.concat(texts, "; ") .. (#hits > 10 and "; and " .. #hits - 10 .. " more" or "")
                    .. ". Nothing was changed. ma3_find_addresses finds free ones. override=True patches them on top of each other." }
            end
            local live = Json.array({})
            local dark, before = {}, ctx.total
            for _, r in ipairs(rows) do
                if output[r] then
                    if active(ctx, r) then live[#live + 1] = r.label else dark[#dark + 1] = r end
                end
            end
            local short = ctx.total - before <= 3 * FRAME_UNITS -- one frame can take the same look again
            if #live > 0 then
                local names = {}
                for i, label in ipairs(live) do if i <= 20 then names[i] = tostring(label) end end
                stop[#stop + 1] = { "would_change_stage", "A cue or a programmer is controlling these fixtures now, and they can jump or go dark: " .. table.concat(names, ", ")
                    .. (#live > 20 and " and " .. #live - 20 .. " more" or "") .. ". Nothing was changed, as allow_live=False asks for.", live = true }
            end
            local function stops(s) return s.always or (s.live and not a.allow_live) or (not s.live and not a.override) end

            local out = { summary = summary, changes = Json.array({}), on_stage_now = #live > 0 and live or nil, collisions = #hits > 0 and conflictsOut(hits) or nil }
            for i, it in ipairs(items) do
                local row = { fixture = it.row.label, name = it.row.name, before = {}, after = {} }
                for prop, v in pairs(it.after) do
                    local f = BY_PROP[prop]
                    local key = f.address and f.address > 1 and "address_" .. f.address or f.key
                    row.before[key], row.after[key] = f.address and it.before[prop] == "" and "none" or it.before[prop], f.address and v == "" and "none" or v
                end
                out.changes[i] = row
            end
            if a.dry_run then
                out.dry_run, out.needs_setup = true, setup and not Setup.allowed() or nil
                for _, s in ipairs(stop) do if stops(s) then out.would_stop = (out.would_stop and out.would_stop .. " " or "") .. s[2] end end
                return out
            end
            -- All reasons at once: one override accepts every one that it is for.
            local first, all = nil, {}
            for _, s in ipairs(stop) do if stops(s) then first = first or s all[#all + 1] = s[2] end end
            if first then fail(first[1], table.concat(all, " And: "), not a.allow_live and #live > 0 and { on_stage_now = live } or nil) end
            if #items == 0 then out.unchanged = true return out end

            -- Everything in one frame: nobody can get in between, and fixtures that change places never share an address on stage.
            local entry = { kind = "patch", summary = summary, setup = setup or nil, items = Json.array({}) }
            for key, v in pairs(more or {}) do entry[key] = v end
            for i, it in ipairs(items) do entry.items[i] = { address = it.row.address, name = it.row.name, before = it.before, after = it.after } end
            ctx:hold(function()
                local gone = Thing.patchOpen()
                if gone then fail("busy", gone) end
                for _, it in ipairs(items) do
                    local h = Obj.at(it.row.address)
                    if not h or tonumber(Obj.field(h, "SubfixtureIndex")) ~= it.row.sf then
                        fail("changed", it.row.address .. " is not the same fixture any more. Nothing was changed.", { retry_safe = true })
                    end
                    for prop, was in pairs(it.before) do
                        if not same(readNow(h, prop), was) then
                            fail("changed", "Somebody changed " .. called(it.row) .. " just now, while I was preparing this. Nothing was changed.", { retry_safe = true })
                        end
                    end
                end
                for _, r in ipairs(next(moved) and rows or {}) do
                    for i in pairs(r.breaks) do
                        if absolute(Obj.text(r.h, "Break" .. i) or "") ~= r.at[i] then
                            fail("changed", "Somebody changed the address of " .. called(r) .. " just now, while I was preparing this. Nothing was changed.", { retry_safe = true })
                        end
                    end
                end
                for _, r in ipairs(short and not a.allow_live and dark or {}) do
                    if active(ctx, r) then
                        fail("changed", "A cue or a programmer took control of " .. called(r) .. " just now, while I was preparing this. Nothing was changed.", { retry_safe = true })
                    end
                end
                local _, id = Thing.change(ctx, entry, function()
                    for i, it in ipairs(items) do
                        for _, prop in ipairs(sortedKeys(it.after)) do
                            local v, f = it.after[prop], BY_PROP[prop]
                            local typed = f.flag and (v and "Yes" or "No") or type(v) == "number" and plain(v) or v
                            local ok, err = pcall(function() ctx:cmd("Set " .. it.row.address .. ' Property "' .. prop .. '" "' .. typed .. '"', true) end)
                            local now = readNow(it.row.h, prop)
                            entry.items[i].after[prop] = now -- also after a refusal: "Illegal value" empties an address
                            if not ok then error(err, 0) end
                            if not same(now, v) then
                                fail("not_applied", "MA3 said OK, but " .. f.key .. " of " .. called(it.row) .. " is \"" .. tostring(now) .. "\" and not \"" .. typed
                                    .. "\". What was changed before that is in the change log, and ma3_undo_change takes it back.")
                            end
                        end
                    end
                end)
                out.change_id = id
            end)
            return out
        end

        -- The addresses for these fixtures as text by break: { [1] = { "1.001", "1.055" } }
        local function addressesFor(list, text)
            local out, given = {}, trim(text)
            if given == "" or lower(given) == "none" then
                for i = 1, BREAKS do
                    out[i] = {}
                    for j, r in ipairs(list) do out[i][j] = r.breaks[i] and "" or nil end
                end
                return out
            end
            local part = 0
            for piece in (given .. ","):gmatch("([^,]*),") do
                local one = trim(piece)
                part = part + 1
                if part > BREAKS then break end
                if one ~= "" then
                    local from = absolute(one)
                    if not from then
                        fail("bad_argument", "\"" .. one .. "\" is not a DMX address. Write universe.address, for example \"3.001\", with universe 1 to " .. UNIVERSES
                            .. " and address 1 to " .. CHANNELS .. ".")
                    end
                    local sizes = {}
                    for j, r in ipairs(list) do
                        sizes[j] = r.breaks[part] or fail("bad_argument", called(r) .. " has no DMX channels" .. (part > 1 and " for address number " .. part or "") .. ", so it cannot be patched.")
                    end
                    local places = inARow(sizes, from)
                    if not places then fail("bad_argument", "From " .. one .. " on there are not enough addresses for " .. #list .. " fixtures.") end
                    if places[1] ~= from then
                        fail("bad_argument", called(list[1]) .. " needs " .. sizes[1].last + 1 .. " channels, and from " .. one .. " on it would not fit into universe "
                            .. from // CHANNELS + 1 .. ". The last address for it there is " .. written((from // CHANNELS + 1) * CHANNELS - sizes[1].last - 1) .. ".")
                    end
                    out[part] = {}
                    for j, at in ipairs(places) do out[part][j] = written(at) end
                end
            end
            return out
        end

        -- "Spot" for three fixtures is Spot 1, Spot 2 and Spot 3, and "Spot 11" is Spot 11, 12 and 13.
        local function namesFor(n, text)
            local name = cleanName(text)
            if not name then fail("bad_argument", "A name is needed. An empty one would be replaced by MA3.") end
            if n == 1 then return { name } end
            local head, number = name:match("^(.-)(%d+)$")
            head, number = head or name .. " ", tonumber(number) or 1
            local out = {}
            for i = 1, n do out[i] = head .. math.floor(number + i - 1) end
            return out
        end

        operation("patch.set", "program", "changing the patch", function(ctx, a)
            if type(a.items) ~= "table" or #a.items == 0 then fail("bad_argument", "Nothing to change was given.") end
            local rows, byFid = readPatch(ctx)
            local items, known, given = {}, {}, {}
            for _, item in ipairs(a.items) do
                local list, any = resolve(ctx, item.fixtures, rows, byFid), false
                local function want(r, prop, v)
                    any = true
                    if not r.address then fail("bad_argument", called(r) .. " has no ID, so it cannot be changed here.") end
                    local it = known[r]
                    if not it then
                        it = { row = r, before = {}, after = {} }
                        known[r], items[#items + 1] = it, it
                    end
                    if it.after[prop] ~= nil then fail("bad_argument", called(r) .. " is in two items with a different " .. BY_PROP[prop].key .. ".") end
                    it.before[prop], it.after[prop] = readNow(r.h, prop), v
                end
                if item.address ~= nil then
                    for i, texts in pairs(addressesFor(list, item.address)) do
                        for j, r in ipairs(list) do if texts[j] then want(r, "Break" .. i, texts[j]) end end
                    end
                    any = true
                end
                local names = item.name ~= nil and namesFor(#list, item.name) or nil
                for key, f in pairs(FIELDS) do
                    local v = item[key]
                    if v ~= nil then
                        if f.flag then
                            if type(v) ~= "boolean" then fail("bad_argument", key .. " must be true or false.") end
                        elseif not f.text then
                            if type(v) ~= "number" or v ~= v or v < -720 or v > 720 then fail("bad_argument", key .. " must be from -720 to 720 degrees.") end
                        elseif key == "note" then
                            v = trim(v)
                            if v:find('["$' .. CONTROL .. "]") then fail("bad_argument", "Quotes, $ and line breaks are not possible in a note.") end
                        end
                        for j, r in ipairs(list) do want(r, f.prop, names and key == "name" and names[j] or v) end
                    end
                end
                if not any then fail("bad_argument", "Nothing to change was given for " .. tostring(item.fixtures) .. ".") end
                given[#given + 1] = item.fixtures
                ctx:work(20)
            end
            local keys, really = {}, {}
            for _, it in ipairs(items) do
                for prop, v in pairs(it.after) do
                    if same(it.before[prop], v) then it.before[prop], it.after[prop] = nil, nil else keys[(BY_PROP[prop].key:gsub("_", " "))] = true end
                end
                if next(it.after) ~= nil then really[#really + 1] = it end
            end
            -- One address takes the console 2 ms, and all of them happen in one frame.
            local many = 0
            for _, it in ipairs(really) do
                for prop in pairs(it.after) do if BY_PROP[prop].address then many = many + 1 end end
            end
            if many > 200 then fail("bad_argument", "These are " .. many .. " new addresses. Change at most 200 at once, so that the console does not stand still.") end
            if #really > 1000 then fail("bad_argument", "These are " .. #really .. " fixtures. Change at most 1000 at once.") end
            return carryOut(ctx, a, rows, really, "Patch of " .. table.concat(given, " + "):sub(1, 120) .. ": " .. table.concat(sortedKeys(keys), ", "))
        end)

        -- Addresses go back all at once, so it does not matter when they are taken in between, as after a swap.
        Thing.undo.patch = function(ctx, change, a)
            local rows = readPatch(ctx)
            local byAddress, items, newer = {}, {}, {}
            for _, r in ipairs(rows) do if r.address then byAddress[r.address] = r end end
            for _, item in ipairs(change.items or {}) do
                local r = byAddress[item.address]
                local it = { row = r, before = {}, after = {} }
                if not r then newer[#newer + 1] = item.address .. " does not exist any more" end
                for prop, was in pairs(r and item.before or {}) do
                    local now, f = readNow(r.h, prop), BY_PROP[prop]
                    if f.address and not r.breaks[f.address] then
                        newer[#newer + 1] = called(r) .. " has another mode now"
                    elseif not same(now, was) then
                        if not same(now, item.after[prop]) then newer[#newer + 1] = f.key .. " of " .. called(r) .. " is \"" .. tostring(now) .. "\" now" end
                        it.before[prop], it.after[prop] = now, was
                    end
                end
                if next(it.after) ~= nil then items[#items + 1] = it end
            end
            local problems = {}
            if #newer > 0 then
                problems[1] = { "changed", "Somebody changed the same things since then: " .. table.concat(newer, "; ", 1, math.min(#newer, 20))
                    .. ". Nothing was undone. To lose the newer values, use override=True." }
            end
            if #items == 0 and not a.dry_run and (#newer == 0 or a.override) then Thing.nothingLeft(problems[1] and problems[1][2]) end
            local again = tostring(change.summary):match("^Undid: (.*)$")
            local out = carryOut(ctx, a, rows, items, again and "Redid: " .. again or "Undid: " .. tostring(change.summary):gsub("^Redid: ", ""),
                { undo_of = change.id }, problems)
            out.undone = not a.dry_run and change.id or nil
            return out
        end
    end
    patch()
end
-- end patch


-- ---- the patch: adding and deleting fixtures ----------------------------------

-- begin fixtures
do
    -- MA3 changes a copy of the patch. ChangeDestination "ShowData"."Patch" opens it, for one user at a time,
    -- and ChangeDestination Root puts it in the place of the old one. Every handle of a fixture, a type or a mode
    -- is another one afterwards. All fixtures and channels behind a deleted fixture get other numbers.
    -- Never use AddFixtures for this: it reads memory that is not its own. On onPC 2.5.1 it crashed the whole
    -- console most of the time, also when it was called exactly as the manual says.
    local Rig = { MOST = 200, UNIVERSES = 1024 }
    Rig.OPEN_HERE = "The patch is open at this station (if no patch menu is open there, ChangeDestination Root closes it)"
    Rig.NO_WAY_BACK = "MA3 cannot bring deleted fixtures back, and Oops does not do it either."

    -- To be called after every change: nothing that was remembered under a number counts any more.
    function Rig.forget(ctx)
        ctx.fixtures, ctx.children, ctx.channelLists, ctx.channelMap, ctx.groups, ctx.breaks = nil, nil, nil, nil, nil, nil
        ctx.channels, G.ours = {}, nil
    end

    -- The patch that is in use, or the copy while this station has it open.
    function Rig.patch()
        local ok, p = pcall(function() return Patch() end)
        if not ok or not Obj.is(p) then fail("unreadable", "The patch cannot be read.") end
        return p
    end

    function Rig.isOpen() return Obj.name(Rig.patch()) ~= "LivePatch" end

    -- To be called before anything is saved or opened. When another user has the patch open, MA3 stands still for
    -- more than five seconds on the command that opens it, and only then refuses.
    function Rig.needFree()
        if Rig.isOpen() then Rig.sayNo(Rig.OPEN_HERE) end
        if Obj.text(Rig.patch(), "Owned") == "Yes" then Rig.sayNo() end
    end

    function Rig.sayNo(what)
        fail("busy", (what or "Somebody has the patch open at the moment") .. ", and only one user at a time can change it. Nothing was changed. "
            .. "Ask the operator to close the patch menu, then try again.", { retry_safe = true })
    end

    -- Where the commands of this station go, as an address.
    function Rig.destination()
        local ok, address = pcall(function() return CmdObj().Destination:Addr() end)
        return ok and address ~= nil and tostring(address) or nil
    end

    -- Goes to an object below the opened patch.   steps: the way from the patch;  h: where that has to lead
    function Rig.enter(ctx, steps, h)
        for _, step in ipairs(steps) do ctx:cmd("ChangeDestination " .. step) end
        if not h or Rig.destination() ~= Obj.addr(h) then fail("not_applied", "MA3 said OK, but it did not go to the place in the patch where this has to be done. Nothing was changed there.") end
    end

    -- Runs work(patch) with the patch open and closes it again whatever happens. The console waits meanwhile, so
    -- nobody can come in between, and the patch cannot stay open because the plugin was ended.
    function Rig.edit(ctx, work)
        return ctx:atOnce(function()
            Rig.needFree()
            local ok, result = pcall(function()
                ctx:cmd("ChangeDestination Root")
                ctx:cmd('ChangeDestination "ShowData"."Patch"')
                if not Rig.isOpen() then Rig.sayNo("MA3 said OK, but it did not open the patch") end
                return work(Rig.patch())
            end)
            local cleaning = ctx.cleaning
            ctx.cleaning = true
            for _ = 1, 2 do
                pcall(function() ctx:cmd("ChangeDestination Root") end)
                if not Rig.isOpen() then break end
            end
            ctx.cleaning = cleaning
            Rig.forget(ctx)
            if Rig.isOpen() then
                fail("patch_open", "The patch is still open at my station, and it does not close. Until then nobody else can change it, and it is not certain what was changed. "
                    .. "Type ChangeDestination Root at this station.")
            end
            if ok then return result end
            if type(result) == "table" and lower(result.answer or ""):find("multi user", 1, true) then Rig.sayNo() end
            error(result, 0)
        end)
    end

    -- ---- what is there

    -- How many addresses a mode needs for each of its DMX breaks: { [1] = 54 }
    function Rig.sizes(mode)
        local out, t = {}, Obj.field(mode, "DMXFootprint")
        for b, d in pairs(type(t) == "table" and t or {}) do
            local n = type(d) == "table" and d.valid ~= false and tonumber(d.size) or 0
            if tonumber(b) and n > 0 then out[tonumber(b)] = math.floor(n) end
        end
        return out
    end

    function Rig.types(ctx)
        local out = {}
        for i, h in ipairs(Obj.children(Obj.field(Rig.patch(), "FixtureTypes"))) do
            local t = { no = i, name = Obj.name(h) or "?", manufacturer = Obj.text(h, "Manufacturer"), used = tonumber(Obj.text(h, "Used")) or 0, modes = Json.array({}) }
            for j, m in ipairs(Obj.children(Obj.field(h, "DMXModes"))) do
                local sizes, all = Rig.sizes(m), 0
                for _, n in pairs(sizes) do all = all + n end
                t.modes[j] = { no = j, name = Obj.name(m) or "?", addresses = all, sizes = sizes, used = tonumber(Obj.text(m, "Used")) or 0 }
            end
            out[i] = t
            ctx:work(20)
        end
        return out
    end

    function Rig.oneOf(list, wanted, what)
        local text, found, names = lower(trim(wanted or "")), {}, {}
        for _, o in ipairs(list) do
            names[#names + 1] = o.no .. " \"" .. o.name .. "\""
            if text == tostring(o.no) or text == lower(o.name) or (o.manufacturer and text == lower(o.manufacturer .. " " .. o.name)) then found[#found + 1] = o end
        end
        if text == "" and #list == 1 then return list[1] end
        for _, o in ipairs(found) do if text == tostring(o.no) then return o end end
        if #found == 1 then return found[1] end
        if #names > 40 then names = { table.concat(names, ", ", 1, 40), "and more" } end
        fail(#found == 0 and text ~= "" and "not_found" or "bad_argument", (#found > 1 and "Several " .. what .. "s are called \"" .. trim(wanted) .. "\", so give the number."
            or text == "" and "Say which " .. what .. "." or "There is no " .. what .. " \"" .. trim(wanted) .. "\".") .. " There are: " .. table.concat(names, ", ") .. ".")
    end

    -- Addresses are counted through from 1, as "3.001" is the 1025th.
    function Rig.number(text)
        local u, a = tostring(text or ""):match("^ *(%d+)%.(%d+) *$")
        u, a = tonumber(u), tonumber(a)
        return u and u >= 1 and u <= Rig.UNIVERSES and a >= 1 and a <= 512 and (u - 1) * 512 + a or nil
    end

    function Rig.text(n) return string.format("%d.%03d", (n - 1) // 512 + 1, (n - 1) % 512 + 1) end

    -- Everything in the patch: { list = { { sf, h, fid, name, address } }, byId = {}, taken = { { from, to, label } } }
    -- The handles are only good until somebody changes the patch.
    function Rig.fixtures(ctx)
        local out = { list = {}, byId = {}, taken = {} }
        for sf = 0, Fixture.count() - 1 do
            local ok, h = pcall(function() return GetSubfixture(sf) end)
            local mode = ok and h and Obj.field(h, "ModeDirect")
            if ok and h then
                local f = { sf = sf, h = h, fid = tonumber(Obj.field(h, "fid")), cid = tonumber(Obj.field(h, "cid")), name = Obj.name(h), address = trim(Obj.field(h, "patch") or "") }
                f.type, f.mode = Obj.name(Obj.field(h, "FixtureType")), Obj.name(mode)
                out.list[#out.list + 1] = f
                if f.fid then out.byId[f.fid] = f end
                for b, n in pairs(Obj.is(mode) and Rig.sizes(mode) or {}) do
                    local from = Rig.number(Obj.text(h, "Break" .. b)) or b == 1 and Rig.number(f.address)
                    if from then out.taken[#out.taken + 1] = { from = from, to = from + n - 1, label = tostring(f.fid or f.name) } end
                end
            end
            ctx:work(10)
        end
        return out
    end

    -- Addresses for so many fixtures from this one on, as MA3 gives them: one after the other, and the next
    -- universe when one does not fit into the rest. Second result: who has one of them already.
    function Rig.addresses(all, from, size, amount)
        local out, at = {}, from
        for i = 1, amount do
            if (at - 1) % 512 + size > 512 then at = ((at - 1) // 512 + 1) * 512 + 1 end
            if at + size - 1 > Rig.UNIVERSES * 512 then fail("bad_argument", "That goes beyond universe " .. Rig.UNIVERSES .. ".") end
            for _, t in ipairs(all.taken) do if t.from <= at + size - 1 and t.to >= at then return nil, t end end
            out[i], at = at, at + size
        end
        return out
    end

    -- What is going to be added. Stops when something is in the way. Changes nothing.
    function Rig.plan(ctx, a)
        local t = Rig.oneOf(Rig.types(ctx), tostring(a.type or ""), "fixture type")
        local mode = Rig.oneOf(t.modes, tostring(a.mode or ""), "mode of " .. t.name)
        local amount, first = integer(a.amount, "The amount", 1, Rig.MOST), integer(a.first_id, "The first fixture ID", 1, 999999)
        local plan = { type_no = t.no, type = t.name, mode_no = mode.no, mode = mode.name, amount = amount, first = first, fixtures = Json.array({}) }
        local all, used = Rig.fixtures(ctx), {}
        for id = first, first + amount - 1 do if all.byId[id] then used[#used + 1] = id .. " (" .. tostring(all.byId[id].name) .. ")" end end
        if #used > 0 then fail("occupied", "These fixture IDs exist already: " .. table.concat(used, ", ", 1, math.min(#used, 20)) .. (#used > 20 and " ..." or "") .. ". Nothing was changed.") end

        for _, what in ipairs({ "layer", "class" }) do
            local wanted = a[what] ~= nil and trim(a[what]) or ""
            if wanted ~= "" then
                local list = {}
                for i, h in ipairs(Obj.children(Obj.field(Rig.patch(), what == "layer" and "Layers" or "Classes"))) do list[i] = { no = i, name = Obj.name(h) or "?" } end
                plan[what] = Rig.oneOf(list, wanted, what).name -- MA3 ignores one that does not exist
            end
        end

        local name = cleanName(a.name) or cleanName(t.name .. " " .. first)
        if amount > 1 and not name:match("%d$") then name = name .. " 1" end
        plan.name = name
        local base, n = name:match("^(.-)(%d+)$")

        local text, places = trim(a.address or ""), nil
        if text ~= "" then
            local breaks = 0
            for _ in pairs(mode.sizes) do breaks = breaks + 1 end
            if breaks == 0 then fail("bad_argument", t.name .. " (" .. mode.name .. ") needs no DMX addresses. Leave the address out.") end
            if breaks > 1 or not mode.sizes[1] then
                fail("bad_argument", t.name .. " (" .. mode.name .. ") needs " .. breaks .. " separate DMX addresses for each fixture, which I cannot plan. Leave the address out and patch them afterwards.")
            end
            local size, universe = mode.sizes[1], tonumber(text:match("^%d+$"))
            local from, blocked = Rig.number(universe and universe .. ".1" or text), nil
            if not from then fail("bad_argument", "The address must be like \"3.001\", or \"3\" for the first free place from universe 3 on. The universes go from 1 to " .. Rig.UNIVERSES .. ".") end
            repeat
                places, blocked = Rig.addresses(all, from, size, amount)
                from = blocked and blocked.to + 1
                ctx:work(#all.taken)
            until places or not universe
            if not places then
                fail("occupied", "Address " .. Rig.text(blocked.from) .. " to " .. Rig.text(blocked.to) .. " belongs to fixture " .. blocked.label .. ", so " .. amount .. " fixtures with " .. size
                    .. " addresses each do not fit there. Nothing was changed. With only the universe as address I take the first free place.")
            end
        end
        for i = 1, amount do
            plan.fixtures[i] = { fid = first + i - 1, name = base and base .. string.format("%0" .. #n .. "d", tonumber(n) + i - 1) or name, address = places and Rig.text(places[i]) or nil }
        end
        plan.address = places and Rig.text(places[1]) or nil
        plan.summary = "Added " .. amount .. " x " .. t.name .. " (" .. mode.name .. ") as fixture " .. first .. (amount > 1 and " Thru " .. first + amount - 1 or "")
            .. (places and ", addresses " .. Rig.text(places[1]) .. " to " .. Rig.text(places[amount] + mode.sizes[1] - 1) or ", not patched")
        return plan
    end

    -- ---- before a change

    -- After a change of the patch, all layers of the values in a programmer are active on channels where a phaser
    -- runs. The next store then takes the phaser along. So: whose values are there, or nil.
    function Rig.values(ctx)
        local fixtures, users = {}, {}
        for ui, v in pairs(Prog.scan(ctx).rows) do
            local whose, names = Prog.owner(ctx, ui, v)
            fixtures[tostring(Channel.info(ctx, ui).fixture)] = true
            users[names or whose == "ours" and "me" or "somebody"] = true
        end
        local n = countKeys(fixtures)
        if n == 0 then return nil end
        return "There are values of " .. table.concat(sortedKeys(users), ", ") .. " in the programmer, on " .. n .. (n == 1 and " fixture" or " fixtures")
            .. ". When the patch changes, MA3 can make more of them active than before, and the next store takes that along. Clear or store them first"
    end

    function Rig.save(ctx, a)
        if a.save_show == false then return nil end
        local show = Station.network("ShowFile")
        Thing.saveShow(ctx)
        if Station.network("ShowFile") ~= show then
            fail("not_saved", "MA3 saved the show under another name (" .. tostring(Station.network("ShowFile")) .. " instead of " .. tostring(show) .. ") and works in that now. I did not change the patch.")
        end
        local ok, need = pcall(function() return NeedShowSave() end)
        if not ok or need ~= false then fail("not_saved", "MA3 did not save the show, so I did not change the patch. Save it at the console, or go on with save_show=False.") end
        return show
    end

    function Rig.start(ctx, what)
        Setup.require(ctx, what)
        Preview.needClean()
        Rig.needFree()
    end

    -- What is different about the other fixtures.   gone: IDs that do not count, as a set
    function Rig.others(before, now, gone)
        local was, n = {}, 0
        local function key(f) return tostring(f.fid) .. " " .. tostring(f.name) .. " " .. f.address end
        for _, f in ipairs(before.list) do if f.fid and not gone[f.fid] then was[f.fid] = key(f) end end
        for fid, f in pairs(now.byId) do
            if not gone[fid] and was[fid] ~= key(f) then n = n + 1 end
            was[fid] = nil
        end
        return n + countKeys(was)
    end

    function Rig.checkOthers(ctx, before, gone)
        local n = Rig.others(before, Rig.fixtures(ctx), gone)
        if n > 0 then ctx:warn(n .. " other fixtures are different now as well. Probably somebody changed them at the same time. Look at the patch.") end
    end

    -- ---- adding

    Rig.KEPT = { "Name", "Layer", "Class", "PosX", "PosY", "PosZ", "RotX", "RotY", "RotZ" }

    function Rig.record(f)
        local out = Thing.read(f.h, Rig.KEPT)
        out.Address, out.Type, out.Mode = f.address, f.type, f.mode
        return out
    end

    -- Adds what is planned, with the patch open. What MA3 did not add as planned is taken out again.
    function Rig.create(ctx, plan)
        Rig.edit(ctx, function(patch)
            local function child(h, no, name)
                local c = Obj.children(h)[no]
                if not c or Obj.name(c) ~= name then fail("changed", "Somebody changed the fixture types just now. Nothing was changed. Try again.", { retry_safe = true }) end
                return c
            end
            local list = Obj.field(Obj.first(Obj.field(patch, "Stages")), "Fixtures")
            Rig.enter(ctx, { "\"Stages\".1.\"Fixtures\"" }, list)
            local mode = child(Obj.field(child(Obj.field(patch, "FixtureTypes"), plan.type_no, plan.type), "DMXModes"), plan.mode_no, plan.mode)
            for _, f in ipairs(plan.fixtures) do
                if CheckFIDCollision(f.fid) == false then fail("occupied", "MA3 says that fixture ID " .. f.fid .. " is used already. Nothing was changed.") end
                if f.address and CheckDMXCollision(mode, f.address, 1) == false then fail("occupied", "MA3 says that address " .. f.address .. " is used already. Nothing was changed.") end
            end
            local before = #Obj.children(list)
            ctx:check()
            Station.check()
            ctx.touched = true
            local ok, err = pcall(function()
                for _, f in ipairs(plan.fixtures) do
                    local h = list:Append()
                    if not Obj.is(h) then error("no new fixture", 0) end
                    h:Set("ModeDirect", mode)
                    h:Set("FID", tostring(f.fid))
                    h:Set("Name", f.name)
                    if f.address then h:Set("Patch", f.address) end
                    if plan.layer then h:Set("Layer", plan.layer) end
                    if plan.class then h:Set("Class", plan.class) end
                end
            end)
            local now, problem = Obj.children(list), nil
            if not ok or #now ~= before + plan.amount then
                problem = "MA3 added " .. (#now - before) .. " fixtures instead of " .. plan.amount .. (ok and "" or " (" .. tostring(err) .. ")")
            end
            for i, f in ipairs(problem and {} or plan.fixtures) do
                local h = now[before + i]
                local fid, address = tonumber(Obj.field(h, "fid")), trim(Obj.field(h, "patch") or "")
                if fid ~= f.fid or Rig.number(address) ~= Rig.number(f.address) then
                    problem = "Fixture " .. f.fid .. " became " .. tostring(fid) .. " with the address \"" .. address .. "\" instead of \"" .. (f.address or "") .. "\""
                    break
                end
            end
            if not problem then return end
            for i = #now, before + 1, -1 do ctx:cmd("Delete " .. i .. " /NoConfirmation", true) end
            local left = #Obj.children(list) - before
            fail("not_applied", problem .. ". " .. (left == 0 and "I took them out again, so nothing was changed." or left .. " new fixtures are still there. Look at the patch."))
        end)
    end

    -- Does it, reads it back, and writes the change log.   more: other fields for the entry
    function Rig.add(ctx, plan, make, more)
        local entry = { kind = "fixtures_added", summary = plan.summary, plan = plan, setup = true, items = Json.array({}) }
        for key, v in pairs(more or {}) do entry[key] = v end
        local _, id = Thing.change(ctx, entry, function()
            local before
            ctx:hold(function()
                Rig.forget(ctx)
                before = Rig.fixtures(ctx)
                if Json.encode(make()) ~= Json.encode(plan) then fail("changed", "Somebody changed the patch just now. Nothing was changed. Try again.", { retry_safe = true }) end
                Rig.create(ctx, plan)
            end)
            local all
            local function there()
                all = Rig.fixtures(ctx)
                for _, f in ipairs(plan.fixtures) do
                    local now = all.byId[f.fid]
                    if not now or now.type ~= plan.type or now.mode ~= plan.mode or Rig.number(now.address) ~= Rig.number(f.address) then return false end
                end
                return true
            end
            if not ctx:waitFor(5, there) then
                for _, f in ipairs(plan.fixtures) do -- so that the undo knows which ones are from here
                    local now = not before.byId[f.fid] and all.byId[f.fid]
                    if now then entry.items[#entry.items + 1] = { fid = f.fid, after = Rig.record(now) } end
                end
                fail("not_applied", "MA3 said OK, but the new fixtures are not in the patch as planned. Look at the patch, and undo this change if some of them are there.")
            end
            local gone, names = {}, 0
            for i, f in ipairs(plan.fixtures) do
                local now = all.byId[f.fid]
                gone[f.fid], f.name = true, now.name
                entry.items[i] = { fid = f.fid, after = Rig.record(now) }
                if plan.layer and not entry.items[i].after.Layer:find(plan.layer, 1, true) or plan.class and not entry.items[i].after.Class:find(plan.class, 1, true) then names = names + 1 end
            end
            if names > 0 then ctx:warn("MA3 did not put " .. names .. " of the fixtures on the layer or in the class that was asked for.") end
            Rig.checkOthers(ctx, before, gone)
        end)
        return id
    end

    -- ---- deleting

    -- The IDs in a selection, without selecting anything.
    function Rig.ids(ctx, text, all)
        local set = {}
        for _, term in ipairs(Selection.parse(text)) do
            local found, from, to = {}, term.text:match("^Fixture (%d+) Thru *(%d*)$")
            if term.kind == "Fixture" and term.text:match("^Fixture %d+$") then from = term.text:match("%d+") to = from end
            if from then
                for fid in pairs(all.byId) do if fid >= tonumber(from) and fid <= (tonumber(to) or math.huge) then found[fid] = true end end
            elseif term.kind == "Group" and not term.range then
                local group = Obj.at(term.text)
                if not group then fail("not_found", term.text .. " does not exist.") end
                local sfs = {}
                for _, row in ipairs(Obj.get(group, "SelectionData") or {}) do sfs[tonumber(row.sf_index) or -1] = true end
                for _, f in ipairs(all.list) do if sfs[f.sf] and f.fid then found[f.fid] = true end end
            else
                fail("bad_argument", "Only whole fixtures can be deleted. Name them by their ID, for example \"101 Thru 112 + 115\", or one group at a time.")
            end
            if next(found) == nil then fail("not_found", term.text .. ": there are no such fixtures in the patch.") end
            for fid in pairs(found) do set[fid] = term.op == "+" or nil end
        end
        local out = sortedKeys(set)
        if #out == 0 then fail("bad_argument", "No fixtures are left in this selection.") end
        if #out > Rig.MOST then fail("bad_argument", "These are " .. #out .. " fixtures. Delete at most " .. Rig.MOST .. " in one call.") end
        return out
    end

    -- Who uses these fixtures: { groups =, worlds =, layouts =, presets =, sequences =, inside =, live = } without what
    -- is empty, and all of it as a text (nil for nothing).
    function Rig.uses(ctx, ids, all)
        local set, mine, out, words = {}, {}, {}, {}
        for _, fid in ipairs(ids) do set[all.byId[fid].sf], mine[fid] = true, true end
        set = Fixture.family(ctx, set)
        local channels, names = channelsOn(ctx, set), {}
        for _, f in ipairs(all.list) do if set[f.sf] and f.name then names[f.name] = true end end
        local function note(key, value, what)
            if not out[key] then out[key], words[#words + 1] = Json.array({}), { key, what } end
            table.insert(out[key], value)
        end
        for _, f in ipairs(all.list) do if set[f.sf] and f.fid and not mine[f.fid] then note("inside", f.fid, "other fixtures inside them") end end
        for _, f in ipairs(all.list) do
            local main = not f.fid and Obj.get(f.h, "MultipatchMain")
            if Obj.is(main) and set[tonumber(Obj.field(main, "SubfixtureIndex")) or -1] then
                note("multipatch", { of = tonumber(Obj.field(main, "fid")), name = f.name, address = f.address ~= "" and f.address or nil }, "multipatch fixtures of them")
            end
        end
        local function lookIn(pools, name) -- name: of a data pool that is not the one in use
            for _, kind in ipairs({ "Groups", "Worlds" }) do
                for _, h in ipairs(Obj.children(Obj.field(pools, kind))) do
                    local n, rows = 0, Obj.get(h, "SelectionData")
                    for _, row in ipairs(type(rows) == "table" and rows or {}) do if set[tonumber(row.sf_index) or -1] then n = n + 1 end end
                    if n > 0 then note(lower(kind), { no = Obj.no(h), name = Obj.name(h), data_pool = name, fixtures_used = n }, lower(kind)) end
                    ctx:work(5)
                end
            end
            for _, y in ipairs(Obj.children(Obj.field(pools, "Layouts"))) do
                local n = 0
                for _, e in ipairs(Obj.children(y)) do
                    -- Once somebody had the patch open, the object of an element is gone until the show is loaded again. Its
                    -- name is still there, so this can also find another fixture with the same name.
                    local ok, name = pcall(function() return e:Get("Object", Enums.Roles.Display) end)
                    if ok and Obj.text(e, "AssignType") == "Fixture" and names[tostring(name)] then n = n + 1 end
                    ctx:work(1)
                end
                if n > 0 then note("layouts", { no = Obj.no(y), name = Obj.name(y), data_pool = name, elements = n }, "layouts") end
            end
            for _, pool in ipairs(Obj.children(Obj.field(pools, "PresetPools"))) do
                for _, h in ipairs(Obj.children(pool)) do
                    local ok, data = pcall(function() return GetPresetData(h, false, false) end)
                    for key, d in pairs(ok and type(data) == "table" and data or {}) do
                        if type(key) == "number" and type(d) == "table" and channels[tonumber(d.ui_channel_index) or key] then
                            note("presets", tostring(Obj.no(pool)) .. "." .. tostring(Obj.no(h)) .. " " .. tostring(Obj.name(h)) .. (name and " (data pool " .. name .. ")" or ""), "presets")
                            break
                        end
                    end
                    ctx:work(20)
                end
            end
            for i, h in ipairs(Obj.children(name and Obj.field(pools, "Sequences") or Seq.pool(ctx))) do
                local cues = {}
                ctx.step = "sequence " .. i
                for _, c in ipairs(Obj.name(h) ~= BACKUP_SEQUENCE_NAME and Seq.cues({ no = Obj.no(h), h = h }) or {}) do
                    local n = 0
                    for _, p in ipairs(Cue.values(ctx, c.h)) do for ui in pairs(p.rows) do if channels[math.floor(ui)] then n = n + 1 end end end
                    if n > 0 then cues[#cues + 1] = cueText(c.k) end
                end
                if #cues > 0 then note("sequences", { sequence = Obj.no(h), sequence_name = Obj.name(h), data_pool = name, in_cues = table.concat(cues, ", ", 1, math.min(#cues, 50)) .. (#cues > 50 and " ..." or "") }, "sequences") end
            end
        end
        local current = DataPool()
        lookIn(current)
        for _, pool in ipairs(Obj.children(Obj.field(ShowData(), "DataPools"))) do
            if Obj.addr(pool) ~= Obj.addr(current) then lookIn(pool, tostring(Obj.name(pool) or Obj.no(pool))) end
        end
        for ui in pairs(channels) do
            local source = Channel.source(ui) or Channel.source(ui + Value.RELATIVE)
            if source then out.live = true break end
        end
        for i, w in ipairs(words) do words[i] = #out[w[1]] .. " " .. (#out[w[1]] == 1 and not w[2]:find("them$") and w[2]:gsub("s$", "") or w[2]) end
        return out, #words > 0 and table.concat(words, ", ") or nil
    end

    -- Takes these fixtures out of the patch. Those with the same parent are done together: after each time that the
    -- patch closes, all handles are new.
    function Rig.remove(ctx, ids)
        local wanted = {}
        for _, fid in ipairs(ids) do wanted[fid] = true end
        for _ = 1, #ids do
            local again = Rig.edit(ctx, function(patch)
                local found, parent, way
                local function look(h, path)
                    for i, c in ipairs(Obj.children(h)) do
                        local fid = tonumber(Obj.field(c, "fid"))
                        if fid and wanted[fid] then
                            if parent == nil then parent, way, found = h, path, {} end
                            if parent == h then found[#found + 1] = { at = i, fid = fid } end
                        else
                            local deeper = { table.unpack(path) }
                            deeper[#deeper + 1] = tostring(i)
                            look(c, deeper)
                        end
                    end
                end
                for i, stage in ipairs(Obj.children(Obj.field(patch, "Stages"))) do look(Obj.field(stage, "Fixtures"), { "\"Stages\"." .. i .. ".\"Fixtures\"" }) end
                if not parent then return false end
                Rig.enter(ctx, way, parent)
                for i = #found, 1, -1 do -- from the end: the ones before keep their place
                    local f, was = found[i], Obj.children(parent)
                    -- Except when multipatch fixtures went: MA3 deletes them together with their main fixture.
                    if not was[f.at] or tonumber(Obj.field(was[f.at], "fid")) ~= f.fid then
                        f.at = nil
                        for at, h in ipairs(was) do if tonumber(Obj.field(h, "fid")) == f.fid then f.at = at break end end
                        if not f.at then fail("changed", "Fixture " .. f.fid .. " is not where it was just now.") end
                    end
                    ctx:cmd("Delete " .. f.at .. " /NoConfirmation", true)
                    local now = Obj.children(parent)
                    if #now >= #was or (now[f.at] and tonumber(Obj.field(now[f.at], "fid")) == f.fid) then
                        fail("not_applied", "MA3 said OK, but fixture " .. f.fid .. " is still in the patch.")
                    end
                end
                return true
            end)
            if not again then return end
        end
    end

    function Rig.delete(ctx, ids, summary, more)
        local entry = { kind = "fixtures_deleted", summary = summary, setup = true, items = Json.array({}) }
        for key, v in pairs(more or {}) do entry[key] = v end
        local all = Rig.fixtures(ctx)
        for i, fid in ipairs(ids) do entry.items[i] = { fid = fid, before = Rig.record(all.byId[fid]) } end
        local _, id = Thing.change(ctx, entry, function()
            local before, gone = nil, {}
            local ok, err = pcall(function()
                ctx:hold(function()
                    Rig.forget(ctx)
                    before = Rig.fixtures(ctx)
                    for i, fid in ipairs(ids) do
                        local f = before.byId[fid]
                        if not f or Json.encode(Rig.record(f)) ~= Json.encode(entry.items[i].before) then
                            fail("changed", "Somebody changed fixture " .. fid .. " just now. Nothing was changed. Try again.", { retry_safe = true })
                        end
                        gone[fid] = true
                    end
                    for _, f in ipairs(more and more.inside or {}) do gone[f] = true end
                    Rig.remove(ctx, ids)
                end)
            end)
            local left
            ctx.cleaning = not ok
            local done = ctx:waitFor(ok and 5 or 0, function()
                left = {}
                local now = Rig.fixtures(ctx)
                for _, fid in ipairs(ids) do if now.byId[fid] then left[#left + 1] = fid end end
                return #left == 0
            end)
            entry.left = #left > 0 and Json.array(left) or nil
            if not ok then
                if type(err) == "table" and #left < #ids then err.message = err.message .. " " .. (#ids - #left) .. " of the " .. #ids .. " fixtures are gone. Still there: " .. (#left > 0 and table.concat(left, ", ") or "none") .. "." end
                error(err, 0)
            end
            if not done then fail("not_applied", "MA3 said OK, but these fixtures are still in the patch: " .. table.concat(left, ", ") .. ".") end
            Rig.checkOthers(ctx, before, gone)
        end)
        return id
    end

    -- ---- the library

    -- The files that Import Library knows, by their name: { ["ayrton@alienpix-rs.xml"] = "MA" or "user" }
    function Rig.library()
        local out = {}
        for _, place in ipairs({ { "FixtureLibrary", "/grandma3", "MA" }, { "UserFixtures", "", "user" } }) do
            local ok, files = pcall(function() return DirList(GetPath(Enums.PathType[place[1]]) .. place[2], "*.xml") end)
            for _, f in ipairs(ok and type(files) == "table" and files or {}) do if f.name then out[tostring(f.name)] = place[3] end end
        end
        return out
    end

    function Rig.bring(ctx, file, more)
        local entry = { kind = "types_added", summary = "Imported the fixture type " .. file, file = file, setup = true, items = Json.array({}) }
        for key, v in pairs(more or {}) do entry[key] = v end
        local _, id = Thing.change(ctx, entry, function()
            local before = #Rig.types(ctx)
            ctx:hold(function()
                Rig.edit(ctx, function(patch)
                    Rig.enter(ctx, { "\"FixtureTypes\"" }, Obj.field(patch, "FixtureTypes"))
                    ctx:cmd('Import Library "' .. file .. '" /NoConfirmation', true)
                end)
            end)
            local types
            if not ctx:waitFor(5, function() types = Rig.types(ctx) return #types > before end) then
                fail("not_applied", "MA3 said OK, but there is no new fixture type.")
            end
            for i = before + 1, #types do entry.items[#entry.items + 1] = { no = types[i].no, name = types[i].name } end
        end)
        return id, entry
    end

    -- ---- operations

    operation("fixtures.types", "read", "the list", function(ctx, a)
        local out, files, search = Rig.types(ctx), nil, lower(trim(a.search or ""))
        for _, t in ipairs(out) do for _, m in ipairs(t.modes) do m.sizes = nil end end
        if search ~= "" then
            files = Json.array({})
            for _, name in ipairs(sortedKeys(Rig.library())) do
                if lower(name):find(search, 1, true) and #files < 100 then files[#files + 1] = name end
            end
        end
        return { types = Json.array(out), library = files }
    end)

    operation("fixtures.import", "program", "importing a fixture type", function(ctx, a)
        if not a.dry_run then Rig.start(ctx, "importing a fixture type") end
        local file = trim(a.file or "")
        if not file:find("%.xml$") then file = file .. ".xml" end
        if not Rig.library()[file] or file:find('["$]') then fail("not_found", "The library has no file \"" .. file .. "\". ma3_list_fixture_types(search=\"...\") lists what can be imported.") end
        local there, problem
        for _, t in ipairs(Rig.types(ctx)) do
            if lower(tostring(t.manufacturer) .. "@" .. t.name .. ".xml") == lower(file) then there = t end
        end
        if there then problem = "The show has this fixture type already: number " .. there.no .. ", \"" .. there.name .. "\". Nothing was changed. override=True imports it once more." end
        local values = Rig.values(ctx)
        if a.dry_run then return { dry_run = true, file = file, would_stop = not a.override and problem or not a.allow_live and values or nil } end
        if problem and not a.override then fail("occupied", problem) end
        if values and not a.allow_live then fail("programmer_in_use", values .. ", or go on with allow_live=True. Nothing was changed.") end
        local show = Rig.save(ctx, a)
        local id, entry = Rig.bring(ctx, file, { saved_show = show })
        return { imported = entry.items, file = file, saved_show = show, change_id = id }
    end)

    operation("fixtures.add", "program", "adding fixtures", function(ctx, a)
        if not a.dry_run then Rig.start(ctx, "adding fixtures") end
        local plan = Rig.plan(ctx, a)
        local values = Rig.values(ctx)
        local out = { type = plan.type, mode = plan.mode, layer = plan.layer, class = plan.class, added = plan.fixtures, summary = plan.summary }
        if a.dry_run then
            out.dry_run, out.would_stop, out.would_add, out.added = true, not a.allow_live and values or nil, plan.fixtures, nil
            out.summary = nil
            return out
        end
        if values and not a.allow_live then fail("programmer_in_use", values .. ", or go on with allow_live=True. Nothing was changed.") end
        out.saved_show = Rig.save(ctx, a)
        out.change_id = Rig.add(ctx, plan, function() return Rig.plan(ctx, a) end, { saved_show = out.saved_show })
        return out
    end)

    operation("fixtures.delete", "program", "deleting fixtures", function(ctx, a)
        if not a.dry_run then Rig.start(ctx, "deleting fixtures") end
        local ids, uses, text, problem, live, list
        local function look()
            local all = Rig.fixtures(ctx)
            ids = Rig.ids(ctx, a.fixtures, all)
            uses, text = Rig.uses(ctx, ids, all)
            list = Json.array({})
            for i, fid in ipairs(ids) do local f = all.byId[fid] list[i] = { fid = fid, name = f.name, type = f.type, address = f.address ~= "" and f.address or nil } end
            problem = text and "These fixtures are used: " .. text .. ". All of that is lost for them. " .. Rig.NO_WAY_BACK .. " Ask the operator, then use override=True." or nil
            live = Rig.values(ctx)
        end
        look()
        if a.dry_run then
            return { dry_run = true, would_delete = list, used_by = text and uses or nil,
                would_stop = not a.override and problem or not a.allow_live and live or nil }
        end
        local function stop()
            if problem and not a.override then fail("in_use", problem .. " Nothing was changed.", { result = { used_by = uses } }) end
            if live and not a.allow_live then fail("programmer_in_use", live .. ", or go on with allow_live=True. Nothing was changed.") end
        end
        stop()
        local show = Rig.save(ctx, a)
        if show then
            Rig.forget(ctx)
            look() -- saving takes a while
            stop()
        end
        local id = Rig.delete(ctx, ids, "Deleted " .. (#ids == 1 and "fixture " .. ids[1] or #ids .. " fixtures: " .. table.concat(ids, ", ", 1, math.min(#ids, 12)) .. (#ids > 12 and " ..." or "")),
            { saved_show = show, inside = uses.inside, used_by = text })
        ctx:warn(Rig.NO_WAY_BACK .. (show and " The show was saved as \"" .. show .. "\" right before. Loading that file is the only way back, and it also loses everything that was done since. Do not save over it: keep a copy when you may need it."
            or " The show was not saved before this."))
        ctx:warn("The console numbers its channels anew after this. Read cues again before you change them. An earlier change of a cue may no longer be possible to undo.")
        return { deleted = list, used_by = text and uses or nil, saved_show = show, change_id = id }
    end)

    -- ---- undo

    Thing.undo.fixtures_added = function(ctx, change, a)
        if not a.dry_run then Rig.start(ctx, "taking added fixtures out again") end
        local all, ids, newer, added = Rig.fixtures(ctx), {}, {}, {}
        for _, item in ipairs(change.items or {}) do if item.after then added[math.floor(item.fid)] = item.after end end
        if next(added) == nil then fail("cannot_undo", "This change did not add any fixtures, so there is nothing to undo. Fixtures with these IDs are from somebody else.") end
        for _, f in ipairs(change.plan.fixtures) do
            local was = added[math.floor(f.fid)]
            local now = was and all.byId[math.floor(f.fid)] -- one that was not added here belongs to somebody else
            if now and (now.type ~= change.plan.type or now.mode ~= change.plan.mode) then
                fail("changed", "Fixture " .. math.floor(f.fid) .. " is another one now (" .. tostring(now.type) .. "), so nothing was undone.")
            end
            if now then
                ids[#ids + 1] = math.floor(f.fid)
                local is, different = Rig.record(now), {}
                for _, name in ipairs(sortedKeys(is)) do if was and is[name] ~= was[name] then different[#different + 1] = name end end
                if #different > 0 then newer[#newer + 1] = "somebody changed " .. table.concat(different, ", ") .. " of fixture " .. ids[#ids] end
            elseif was then
                newer[#newer + 1] = "fixture " .. math.floor(f.fid) .. " does not exist any more"
            end
        end
        if #ids == 0 then fail("changed", "None of these fixtures is in the patch any more, so there is nothing to undo.") end
        local uses, text = Rig.uses(ctx, ids, all)
        if text then newer[#newer + 1] = "the fixtures are used by now: " .. text end
        local problem = #newer > 0 and "Since then: " .. table.concat(newer, "; ") .. ". Nothing was undone. To delete them anyway, use override=True." or nil
        local live = Rig.values(ctx)
        local does = Json.array({ "delete fixture " .. table.concat(ids, ", ") })
        if a.dry_run then return { dry_run = true, summary = change.summary, does = does, used_by = text and uses or nil, would_stop = not a.override and problem or not a.override and live or nil } end
        if problem and not a.override then fail("changed", problem) end
        if live and not a.override then fail("programmer_in_use", live .. ", or go on with override=True. Nothing was undone.") end
        local show = problem and Rig.save(ctx, a) or nil
        local id = Rig.delete(ctx, ids, undoneText(change.summary), { undo_of = change.id, plan = not problem and #ids == #change.plan.fixtures and change.plan or nil, saved_show = show, inside = uses.inside })
        return { undone = change.id, summary = change.summary, does = does, saved_show = show, change_id = id }
    end

    Thing.undo.fixtures_deleted = function(ctx, change, a)
        local plan = change.plan
        if not plan then
            fail("cannot_undo", Rig.NO_WAY_BACK .. " It was: " .. tostring(change.summary) .. ". " .. (change.saved_show and "The show was saved as \"" .. change.saved_show .. "\" right before that ("
                .. tostring(change.time) .. "). Only the operator can load that file, or an older one from its backups. That also loses everything that was done since." or "The show was not saved before that."))
        end
        if not a.dry_run then Rig.start(ctx, "adding fixtures again") end
        local function make()
            local p = Rig.plan(ctx, { type = math.floor(plan.type_no), mode = math.floor(plan.mode_no), amount = plan.amount, first_id = plan.first, address = plan.address, name = plan.name, layer = plan.layer, class = plan.class })
            if p.type ~= plan.type or p.mode ~= plan.mode then fail("changed", "The fixture types of the show are others now, so the fixtures were not added again.") end
            p.summary = "Redid: " .. plan.summary
            return p
        end
        local new, values, does = make(), Rig.values(ctx), Json.array({ "add the fixtures again" })
        if a.dry_run then return { dry_run = true, summary = change.summary, does = does, would_stop = not a.override and values or nil } end
        if values and not a.override then fail("programmer_in_use", values .. ", or go on with override=True. Nothing was changed.") end
        local id = Rig.add(ctx, new, make, { undo_of = change.id })
        return { undone = change.id, summary = change.summary, does = does, change_id = id }
    end

    Thing.undo.types_added = function(ctx, change, a)
        if not a.dry_run then Rig.start(ctx, "taking an imported fixture type out again") end
        local types, problem = Rig.types(ctx), nil
        for _, item in ipairs(change.items) do
            local t = types[math.floor(item.no)]
            if not t or t.name ~= item.name then problem = "The fixture types of the show are others now"
            elseif t.used > 0 then problem = "\"" .. t.name .. "\" is used by " .. t.used .. " fixtures now" end
        end
        problem = (problem or #change.items == 0 and "It is not known what was imported") and (problem or "It is not known what was imported") .. ", so nothing was undone." or nil
        local values, does = Rig.values(ctx), Json.array({ "delete the fixture type" })
        if a.dry_run then return { dry_run = true, summary = change.summary, does = does, would_stop = problem or not a.override and values or nil } end
        if problem then fail("changed", problem) end
        if values and not a.override then fail("programmer_in_use", values .. ", or go on with override=True. Nothing was changed.") end
        local entry = { kind = "types_deleted", undo_of = change.id, file = change.file, summary = undoneText(change.summary), setup = true }
        local _, id = Thing.change(ctx, entry, function()
            ctx:hold(function()
                Rig.edit(ctx, function(patch)
                    local list = Obj.field(patch, "FixtureTypes")
                    Rig.enter(ctx, { "\"FixtureTypes\"" }, list)
                    for i = #change.items, 1, -1 do
                        local no = math.floor(change.items[i].no)
                        if Obj.name(Obj.children(list)[no]) ~= change.items[i].name then fail("changed", "Somebody changed the fixture types just now.") end
                        ctx:cmd("Delete " .. no .. " /NoConfirmation", true)
                    end
                end)
            end)
            if not ctx:waitFor(5, function() return #Rig.types(ctx) == #types - #change.items end) then fail("not_applied", "MA3 said OK, but the fixture type is still there.") end
        end)
        return { undone = change.id, summary = change.summary, does = does, change_id = id }
    end

    Thing.undo.types_deleted = function(ctx, change, a)
        if not a.dry_run then Rig.start(ctx, "importing a fixture type") end
        local values, does = Rig.values(ctx), Json.array({ "import " .. change.file .. " again" })
        if a.dry_run then return { dry_run = true, summary = change.summary, does = does, would_stop = not a.override and values or nil } end
        if values and not a.override then fail("programmer_in_use", values .. ", or go on with override=True. Nothing was changed.") end
        local id = Rig.bring(ctx, change.file, { undo_of = change.id, summary = undoneText(change.summary) })
        return { undone = change.id, summary = change.summary, does = does, change_id = id }
    end
end
-- end fixtures


-- ---- sequences and the order of cues ------------------------------------------

-- begin sequences
do (function() -- in a function of its own, because one function can only have 200 local variables
    -- Moving and copying cues, and sequences as a whole. The command Move brings a cue to another number just as
    -- it is, also into another sequence: links, parts, trigger, note and tracking break stay, the cue object is the
    -- same one, and MA3 writes nothing into other cues. That is also how a cue is put away here (into the backup
    -- sequence) and comes back. The trap: at a number that is taken, MA3 pushes the other cue to a new number.
    local MOST_CUES = 300

    -- ---- which cues, and where they go

    -- The cues in these ranges in ascending order.   ranges: { { first, last }, ... }, last can be missing
    local function chosen(ctx, seq, ranges)
        if type(ranges) ~= "table" or #ranges == 0 or #ranges > 100 then fail("bad_argument", "Name at least one cue, for example \"2 Thru 5\".") end
        local out, spans = {}, {}
        for i, r in ipairs(ranges) do
            spans[i] = { cueNumber(r[1]), r[2] and cueNumber(r[2]) or math.huge }
            if spans[i][1] > spans[i][2] then fail("bad_argument", "A range has to go upwards, for example \"2 Thru 5\".") end
        end
        local found = {}
        for _, c in ipairs(Seq.cues(seq)) do
            local wanted = false
            for i, s in ipairs(spans) do if c.k >= s[1] and c.k <= s[2] then wanted, found[i] = true, true end end
            if wanted then out[#out + 1] = c end
            ctx:work(1)
        end
        for i, s in ipairs(spans) do
            if not found[i] then
                fail("not_found", "Sequence " .. seq.no .. " has no cue " .. cueText(s[1])
                    .. (s[2] == s[1] and "" or s[2] == math.huge and " or higher" or " to " .. cueText(s[2])) .. ". Nothing was changed.")
            end
        end
        if #out > MOST_CUES then fail("bad_argument", "These are " .. #out .. " cues. Take at most " .. MOST_CUES .. " at once.") end
        return out
    end

    -- The new number of each cue: with its distance to the first one, or in equal steps.
    local function places(cues, a)
        local to, step, out = cueNumber(a.to), a.step and integer(a.step, "The step (in thousandths)", 1, 999999999) or nil, {}
        for i, c in ipairs(cues) do
            out[i] = to + (step and step * (i - 1) or c.k - cues[1].k)
            if out[i] > 999999999 then fail("bad_argument", "There is no cue number above 999999.999.") end
        end
        return out
    end

    -- Cue numbers for a message.
    local function listed(numbers)
        local out = {}
        for i, k in ipairs(numbers) do
            if i > 10 then out[11] = "..." break end
            out[i] = cueText(k)
        end
        return (#numbers == 1 and "cue " or "cues ") .. table.concat(out, ", ")
    end

    -- ---- what it does to the sequence and the stage
    --
    -- Steps of one sequence, done one after the other:
    --   out, into: number that a cue leaves, and number where one appears. One of them can be nil
    --   snap:      the cue

    local function pageOfStep(s)
        s.page = s.page or pageWith(s.into, s.snap.parts, fieldsOf(s.snap.props))
        return s.page
    end

    local function apply(book, s)
        if s.out then book = Book.with(book, s.out, nil) end
        if s.into then book = Book.with(book, s.into, pageOfStep(s)) end
        return book
    end

    -- Where cue k is after these steps, nil when it is gone. Second result: whether another one has its number.
    local function follow(steps, k, last)
        local gone, replaced = false, false
        for i = 1, last or #steps do
            local s = steps[i]
            if gone then
                replaced = replaced or s.into == k
            elseif s.out == k then
                if s.into then k = s.into else gone = true end
            end
        end
        if gone then return replaced and k or nil, replaced end
        return k, false
    end

    -- The channels that these steps can change, as a set. Everything when a cue gets past another one, because
    -- something else tracks into it there, and when a release or a tracking distance is part of it.
    local function reachOf(ctx, seq, book, steps)
        local out, all, last = {}, false, -1
        for _, page in ipairs(book.pages) do
            local k, replaced = follow(steps, page.k)
            if k and not replaced then all, last = all or k < last, math.max(last, k) end
            ctx:work(1)
        end
        for _, s in ipairs(steps) do
            for _, p in ipairs(s.snap.parts) do for ui in pairs(p.rows) do out[ui] = true end ctx:work(p.count // 4 + 1) end
            all = all or fieldsOf(s.snap.props).release ~= ""
        end
        for _, c in ipairs(all and {} or Seq.cues(seq)) do
            for _, p in ipairs(Cue.parts(c.h)) do all = all or Cue.flag(p.h, "TrackingDistance") ~= nil end
            ctx:work(4)
        end
        for _, page in ipairs(all and book.pages or {}) do
            Book.rows(ctx, book, page.k) -- reads the page
            for _, p in ipairs(page.parts) do for ui in pairs(p.rows) do out[ui] = true end ctx:work(p.count // 4) end
        end
        return out
    end

    -- How many of these channels look different in cue ka of one book and cue kb of another one.
    local function differ(ctx, a, ka, b, kb, channels, way)
        if next(channels) == nil then return 0 end
        local n, x, y = 0, Book.look(ctx, a, ka, channels, way), Book.look(ctx, b, kb, channels, way)
        for ui in pairs(channels) do if not Book.same(x[ui] and x[ui].v, y[ui] and y[ui].v) then n = n + 1 end end
        ctx:work(countKeys(channels) // 4)
        return n
    end

    -- The cues that look different afterwards, by their new number, or nil.
    local function changedCues(ctx, before, after, steps, channels)
        local out = Json.array({})
        for _, page in ipairs(next(channels) ~= nil and before.pages or {}) do
            local k, replaced = follow(steps, page.k)
            if k and not replaced and differ(ctx, before, page.k, after, k, channels) > 0 then out[#out + 1] = k end
        end
        table.sort(out)
        for i, k in ipairs(out) do out[i] = cueText(k) end
        return #out > 0 and out or nil
    end

    local function sharing(ctx, seq)
        ctx.sharing = ctx.sharing or {}
        ctx.sharing[seq.no] = ctx.sharing[seq.no] or Seq.sharing(ctx, seq)
        return ctx.sharing[seq.no]
    end

    -- Whether one of these steps takes cue k from its number.
    local function leaves(steps, k)
        for _, s in ipairs(steps) do if s.out == k then return true end end
        return false
    end

    -- Whether these steps only give cues other numbers, in the same order. Then no cue looks different, and it does
    -- not matter in which one a sequence is. A tracking distance can name a number, so with one it does.
    local function onlyNumbers(ctx, seq, steps)
        local last = -1
        for _, s in ipairs(steps) do if not (s.out and s.into) then return false end end
        for _, c in ipairs(Seq.cues(seq)) do
            local k, replaced = follow(steps, c.k)
            if not k or replaced or k <= last then return false end
            last = k
            for _, p in ipairs(Cue.parts(c.h)) do if Cue.flag(p.h, "TrackingDistance") ~= nil then return false end end
            ctx:work(4)
        end
        return true
    end

    -- The running cues that leave their number, as a text to compare.
    local function standing(ctx, seq, steps)
        local out = {}
        for _, s in ipairs(sharing(ctx, seq)) do
            local playing, current = Seq.playing(ctx, s, true)
            if playing and (not current or leaves(steps, current)) then out[#out + 1] = s.no .. ":" .. tostring(current) end
        end
        return table.concat(out, ",")
    end

    -- What these steps would do to the stage now while sequence s runs, as a sentence, or nil. Second result: whether
    -- nobody may allow it, because the running cue would be taken away or get another place. New numbers in
    -- the same order do nothing.
    local function effectOn(ctx, seq, s, i, steps, quick)
        local playing, current = Seq.playing(ctx, s, quick or i > 1)
        if not playing then return nil end
        local head = "Sequence " .. s.no .. (i > 1 and ", which has the same cues as sequence " .. seq.no .. "," or "") .. " is running"
        if not current then
            local any = false
            for _, step in ipairs(steps) do any = any or step.out ~= nil end
            return head .. ", and its current cue cannot be read", any
        end
        head = head .. " in cue " .. cueText(current)
        local mine, before = leaves(steps, current), Book.open(ctx, s)
        local after, channels, planned = before, reachOf(ctx, s, before, steps), {}
        for j, step in ipairs(steps) do
            local at, replaced = follow(steps, current, j)
            if not at or replaced then return head .. ", which is the cue that would be taken away", true end
            after = apply(after, step)
            local n = differ(ctx, before, current, after, at, channels)
            if n == 0 and before.wraps and before.tracks and not before.first then
                n = differ(ctx, before, current, after, at, channels, { round = true })
            end
            if n > 0 then return head .. ", where this would change " .. n .. (n == 1 and " value" or " values") .. " by tracking", mine end
            if step.out then planned[step.out] = false end
            if step.into then planned[step.into] = { type = step.snap.props.trigger_type or "Go", time = step.snap.props.trigger_time or 0 } end
        end
        local now, new = Seq.goesOn(s, current), Seq.goesOn(s, follow(steps, current), planned)
        local same = not now and not new
        if now and new then
            local k = now.k
            if k ~= Seq.OFF then k = follow(steps, k) end
            same = k == new.k and lower(now.type) == lower(new.type) and Obj.sameTime(now.time, new.time)
        end
        if not same then
            local function name(c) return not c and "nothing" or c.k == Seq.OFF and "the OffCue" or "cue " .. cueText(c.k)
                .. (lower(c.type) ~= "go" and " (trigger " .. c.type .. ")" or "") end
            return head .. ", and " .. name(new) .. " would be the next to play instead of " .. name(now), mine
        end
        return nil
    end

    -- The same for all sequences with these cues.
    local function effectOf(ctx, seq, steps, quick)
        local first
        for i, s in ipairs(sharing(ctx, seq)) do
            local text, never = effectOn(ctx, seq, s, i, steps, quick)
            if never then return text, true end
            first = first or text
        end
        return first
    end

    local function stopIfLive(ctx, effect, never, allowLive)
        if never then Stage.keep(effect) end
        Stage.permit(ctx, effect, allowLive)
    end

    -- For the last look, see Stage.ready: the operator can have gone into one of these cues since "was".
    local function stillStanding(ctx, seq, steps, was)
        if standing(ctx, seq, steps) ~= was then
            fail("changed", "Sequence " .. seq.no .. " went on just now, while I was looking whether it is in one of these cues. Nothing more was changed. Try again.",
                { retry_safe = true })
        end
    end

    -- Tells about tracking distances that name a cue number, when these steps change what that means.
    local function tellDistances(ctx, seq, steps, done)
        local names = {}
        for _, c in ipairs(Seq.cues(seq)) do
            for _, p in ipairs(Cue.parts(c.h)) do
                local text = Cue.flag(p.h, "TrackingDistance")
                local n = text and tonumber(trim(text):match("^%+?%s*(%d+%.?%d*)$"))
                local limit, other = n and math.floor(n * 1000 + 0.5), false
                for _, s in ipairs(limit and steps or {}) do
                    if s.out and s.into then other = other or (s.out <= limit) ~= (s.into <= limit) or (done and s.into or s.out) == c.k end
                end
                if other then names[#names + 1] = cueText(c.k) .. " (until cue " .. cueText(limit) .. ")" break end
            end
            ctx:work(4)
        end
        if #names > 0 then
            ctx:warn("There is a tracking distance with a cue number in cue " .. table.concat(names, ", ")
                .. ". MA3 does not change that number, so check whether it still is the right one.")
        end
    end

    -- Commands in macros and cues that name one of these cues, or the sequence when numbers is nil. MA3 does not
    -- change them. Finds only what is written out: "Goto Cue 5 Sequence 1".
    --   numbers: { [k] = true }
    local function mentions(ctx, seq, numbers)
        local out = Json.array({})
        local function look(where, text)
            text = lower(text or "")
            if text == "" or #out >= 20 then return end
            local no = text:match("sequence%s+(%d+)")
            local found = not numbers and tonumber(no) == seq.no
            if numbers and (not no or tonumber(no) == seq.no) then
                for n in text:gmatch("cue%s+(%d+%.?%d*)") do found = found or numbers[math.floor(tonumber(n) * 1000 + 0.5)] end
            end
            if found then out[#out + 1] = where .. ": " .. text end
        end
        local pools = Obj.parent(Seq.pool(ctx))
        for _, macro in ipairs(pools and Obj.children(Obj.field(pools, "Macros")) or {}) do
            for i, line in ipairs(Obj.children(macro)) do look("Macro " .. tostring(Obj.no(macro)) .. " line " .. i, Obj.text(line, "Command")) ctx:work(2) end
        end
        for _, h in ipairs(Obj.children(Seq.pool(ctx))) do
            if not Backup.named(Obj.name(h)) then
                for _, c in ipairs(Seq.cues({ h = h })) do
                    for _, p in ipairs(Cue.parts(c.h)) do look("Sequence " .. tostring(Obj.no(h)) .. " cue "
                        .. cueText(c.k), Obj.text(p.h, "Command")) ctx:work(2) end
                end
            end
        end
        return #out > 0 and out or nil
    end

    -- ---- doing it

    -- Sequences by their number, looked up once.
    local function finder(ctx, ...)
        local known = {}
        for _, seq in ipairs({ ... }) do known[seq.no] = seq end
        return function(no)
            no = math.floor(no)
            known[no] = known[no] or Seq.resolve(ctx, no)
            return known[no]
        end
    end

    -- Two looks at the same cue, also under another number. Second result: only details differ
    local function sameCue(ctx, a, b)
        if a.print.props ~= b.print.props then return false end
        return a.print.values == b.print.values or (a.readable and b.readable and Cue.sameValues(a.parts, b.parts)), a.print.values ~= b.print.values
    end

    -- Brings one cue to a free number and checks that it is there.
    local function moveOne(ctx, m)
        local from, to = Cue.address(m.from, m.k), Cue.address(m.into, m.to)
        if Cue.find(m.into, m.to) then
            fail("changed", "Somebody created cue " .. cueText(m.to) .. " in sequence " .. m.into.no .. " just now. It was not touched.")
        end
        ctx:cmd("Move " .. from .. " At " .. to .. " /NoConfirmation", true)
        local function there() return Cue.find(m.into, m.to) ~= nil and Cue.find(m.from, m.k) == nil end
        if not there() then
            ctx:pause(0.1)
            if not there() then
                fail("not_applied", "MA3 said OK, but cue " .. cueText(m.k) .. " of sequence " .. m.from.no .. " did not move to " .. cueText(m.to) .. ".")
            end
        end
        m.item.done = true
    end

    -- Moves cues in one go, so that nobody can do anything in between.
    --   seq:   the sequence that the change is about
    --   moves: { { from =, k =, into =, to =, snap = }, ... }, from and into are sequences. Each number has to be
    --          free by then
    --   more:  { allow_live, summary, undo_of, prepare = function to run when nothing can stop it any more }
    -- Returns the entry in the change log, and the steps.
    local function moveAll(ctx, seq, moves, more)
        local entry = { kind = "order", sequence = seq.no, items = Json.array({}), summary = more.summary, undo_of = more.undo_of }
        local steps, watched = {}, {}
        for i, m in ipairs(moves) do
            m.item = { act = "move", sequence = m.from.no, k = m.k, to_sequence = m.into.no, to = m.to, print = m.snap.print, known = m.known }
            entry.items[i] = m.item
            local s = { out = m.from.no == seq.no and m.k or nil, into = m.into.no == seq.no and m.to or nil, snap = m.snap }
            if s.out or s.into then steps[#steps + 1] = s end
            -- The values of many cues take too long to read in one frame. Moving a cue does not lose any.
            if s.out then watched[#watched + 1] = { k = m.k, snap = m.snap, what = #moves > 20 and "props" or nil } end
        end
        local function effect(quick) return effectOf(ctx, seq, steps, quick) end
        local numbers, at = onlyNumbers(ctx, seq, steps), standing(ctx, seq, steps)
        local text, never = effect()
        stopIfLive(ctx, text, never, more.allow_live)
        ctx:openUndo("MCP: " .. tostring(more.summary):sub(1, 60))
        local was = Stage.ready(ctx, seq, watched, function(quick)
            local now, cannot = effect(quick)
            stopIfLive(ctx, now, cannot, more.allow_live)
            return nil
        end, more.allow_live, more.allow_live and not numbers and function() stillStanding(ctx, seq, steps, at) end)
        Log.begin(ctx, entry)
        local ok, err = pcall(function()
            ctx:atOnce(function() for _, m in ipairs(moves) do moveOne(ctx, m) end end)
        end)
        ctx.cleaning = true -- only the log and the answer are missing
        if ok then
            ctx:pause()
            ok, err = pcall(function()
                for _, m in ipairs(moves) do
                    local h = Cue.find(m.into, m.to)
                    m.after = h and Cue.snapshot(ctx, h) or nil
                    if not m.after or not sameCue(ctx, m.snap, m.after) then
                        ctx:warn("Cue " .. cueText(m.to) .. " in sequence " .. m.into.no
                            .. " is not the same as before it moved. Somebody may have changed it in the same moment. Please look at it.")
                    end
                end
            end)
        end
        Log.close(ctx, entry, ok, err)
        for _, place in ipairs(was) do
            local playing, k = Seq.playing(ctx, place.seq, true)
            if playing and (not place.k or k ~= follow(steps, place.k)) then
                ctx:warn("Sequence " .. place.seq.no .. " started or went on to " .. (k and "cue " .. cueText(k) or "another cue")
                    .. " in the same moment. Look at the stage, and tell the operator.")
            end
        end
        return entry, steps
    end

    -- The sequence for what is put away, and the first free number in it.
    local function putAwayTo(ctx)
        local b = Backup.ready(ctx)
        local cues = Seq.cues(b)
        return b, (#cues > 0 and cues[#cues].k // 1000 or 0) + 1
    end

    local function answer(ctx, seq, steps, before)
        local out, after = sequenceHead(seq), before
        for _, s in ipairs(steps) do after = apply(after, s) end
        out.tracks_into = changedCues(ctx, before, after, steps, reachOf(ctx, seq, before, steps))
        if tellOpen(ctx, after, out.tracks_into) then out.breaks_ignored = true end
        return out
    end

    operation("cues.move", "program", "moving cues", function(ctx, a)
        Preview.needClean()
        local seq = Seq.resolve(ctx, a.sequence)
        local cues = chosen(ctx, seq, a.cues)
        local to, moves, leaves, taken, problem = places(cues, a), {}, {}, {}, nil
        for i, c in ipairs(cues) do
            checkEditable(seq, c.k)
            leaves[c.k] = true
            if to[i] ~= c.k then
                local snap = Cue.snapshot(ctx, c.h)
                local seen = a.seen and a.seen[tostring(c.k)]
                -- No value gets lost, so it does not take more than the list of cues. But who has read more knows more.
                local read = type(seen) == "table" and seen[tostring(seq.no)] or nil
                local stop, known = Cue.guard(seq, c.k, snap, seen, a.override, read and read.values and "values" or "props", a.dry_run)
                problem, read = problem or stop, known and read or nil
                moves[#moves + 1] = { from = seq, k = c.k, into = seq, to = to[i], snap = snap, name = snap.props.name,
                    known = read and { props = true, values = read.values == snap.print.values or nil } or nil }
            end
        end
        for _, m in ipairs(moves) do if Cue.find(seq, m.to) and not leaves[m.to] then taken[#taken + 1] = m.to end end
        if #taken > 0 then
            fail("occupied", "In sequence " .. seq.no .. " there is already " .. listed(taken)
                .. ". Nothing was moved. Choose other numbers, or move or delete what is there first.")
        end
        if #moves == 0 then fail("bad_argument", "These cues have these numbers already. Nothing was moved.") end
        -- The order stays the same, so this way each number is free when its turn comes.
        table.sort(moves, function(x, y)
            local upX, upY = x.to > x.k, y.to > y.k
            if upX ~= upY then return upX end
            if upX then return x.k > y.k end
            return x.k < y.k
        end)
        local steps, numbers, before = {}, {}, Book.open(ctx, seq)
        for i, m in ipairs(moves) do steps[i], numbers[m.k] = { out = m.k, into = m.to, snap = m.snap }, true end
        local out = answer(ctx, seq, steps, before)
        tellDistances(ctx, seq, steps)
        out.named_in_commands = mentions(ctx, seq, numbers)
        if out.named_in_commands then ctx:warn("Commands name cues that get another number, see named_in_commands. They are not changed.") end
        local function show()
            out.moved = Json.array({})
            for i, m in ipairs(moves) do out.moved[i] = { from = cueText(m.k), to = cueText(m.to), name = m.name } end
            table.sort(out.moved, function(x, y) return tonumber(x.from) < tonumber(y.from) end)
        end
        show()
        if a.dry_run then
            out.dry_run, out.would_stop, out.live_effect = true, problem and problem.message or nil, effectOf(ctx, seq, steps)
            return out
        end
        local first, last = moves[1], cues[#cues]
        local entry = moveAll(ctx, seq, moves, { allow_live = a.allow_live, summary = "Moved " .. (#moves == 1 and "cue " .. cueText(first.k)
            .. " to " .. cueText(first.to)
            or #moves .. " cues (" .. cueText(cues[1].k) .. " to " .. cueText(last.k) .. ") to " .. cueText(to[1]) .. " and up") .. " in sequence " .. seq.no })
        -- The client forgets the old numbers first, and what it knew about the new ones.
        out.change_id, out.prints = entry.id, Json.array({})
        for _, m in ipairs(moves) do for _, k in ipairs({ m.k, m.to }) do table.insert(out.prints, { k = k }) end end
        for _, m in ipairs(moves) do
            if m.known and m.after and sameCue(ctx, m.snap, m.after) then
                table.insert(out.prints, { k = m.to, print = { props = m.after.print.props, values = m.known.values and m.after.print.values or nil } })
            end
        end
        return out
    end)

    operation("cues.copy", "program", "copying cues", function(ctx, a)
        Preview.needClean()
        local from = Seq.resolve(ctx, a.sequence)
        local seq = a.to_sequence and Seq.resolve(ctx, a.to_sequence) or from
        local cues = chosen(ctx, from, a.cues)
        local to, items, taken, source, same = places(cues, a), {}, {}, {}, false
        for _, s in ipairs(sharing(ctx, seq)) do same = same or s.no == from.no end
        for _, c in ipairs(cues) do source[c.k] = same or nil end
        local steps = {}
        for i, c in ipairs(cues) do
            checkEditable(seq, to[i])
            if source[to[i]] then
                fail("bad_argument", "Cue " .. cueText(to[i])
                    .. " is one of the cues to copy, and one of the numbers to copy to. Nothing was copied. Choose a number behind them.")
            end
            local item = { k = c.k, h = c.h, to = to[i], snap = Cue.snapshot(ctx, c.h) }
            if not item.snap.readable then
                fail("unreadable", "The console does not hand out the values of cue " .. cueText(c.k)
                    .. ", so a copy could not be checked. Nothing was copied.")
            end
            local old = Cue.find(seq, to[i])
            if old then
                taken[#taken + 1], item.old = to[i], Cue.snapshot(ctx, old)
                steps[#steps + 1] = { out = to[i], snap = item.old }
            end
            steps[#steps + 1] = { into = to[i], snap = item.snap }
            items[i] = item
        end
        local problem = #taken > 0 and not a.override and "In sequence " .. seq.no .. " there is already " .. listed(taken)
            .. ". Nothing was copied. Choose other numbers, or replace what is there with override=True." or nil
        if problem and not a.dry_run then fail("occupied", problem) end
        local out = answer(ctx, seq, steps, Book.open(ctx, seq))
        if from.no ~= seq.no then out.from_sequence = from.no end
        out.copied, out.replaced = Json.array({}), #taken > 0 and Json.array({}) or nil
        for i, item in ipairs(items) do out.copied[i] = { from = cueText(item.k), to = cueText(item.to), name = item.snap.props.name, values = item.snap.count } end
        for i, k in ipairs(taken) do out.replaced[i] = cueText(k) end
        for _, item in ipairs(items) do
            for _, p in ipairs(item.snap.props.parts) do
                if p.tracking_distance and not trim(p.tracking_distance):find("^[^%d+]") then
                    ctx:warn("Cue " .. cueText(item.k) .. " has a tracking distance with a cue number (" .. trim(p.tracking_distance)
                        .. "). The copy gets the same number. Check whether that is right.")
                    break
                end
            end
        end
        if a.dry_run then
            out.dry_run, out.would_stop, out.live_effect = true, problem, effectOf(ctx, seq, steps)
            return out
        end
        local text, never = effectOf(ctx, seq, steps)
        stopIfLive(ctx, text, never, a.allow_live)
        local away, free
        local entry = { kind = "order", sequence = seq.no, items = Json.array({}), summary = "Copied " .. (#cues == 1 and "cue " .. cueText(cues[1].k)
            or #cues .. " cues (" .. cueText(cues[1].k) .. " to " .. cueText(cues[#cues].k) .. ")") .. (from.no ~= seq.no and " of sequence " .. from.no or "")
            .. " to cue " .. cueText(to[1]) .. (#cues > 1 and " and up" or "") .. " in sequence " .. seq.no }
        ctx:openUndo("MCP: " .. entry.summary:sub(1, 60))
        if #taken > 0 then away, free = putAwayTo(ctx) end
        local begun, at = false, 1
        local ok, err = pcall(function()
            for _, item in ipairs(items) do
                local rest = {}
                for j = at, #steps do rest[#rest + 1] = steps[j] end
                local was = standing(ctx, seq, rest)
                Stage.keep(item.old and Stage.holds(ctx, seq, item.to))
                Stage.ready(ctx, seq, { { k = item.to, snap = item.old } }, function(quick)
                    local now, cannot = effectOf(ctx, seq, rest, quick)
                    stopIfLive(ctx, now, cannot, a.allow_live)
                    return nil
                end, a.allow_live, function()
                    Cue.unchanged(ctx, from, item.k, item.snap)
                    if a.allow_live then stillStanding(ctx, seq, rest, was) end
                end)
                if not begun then Log.begin(ctx, entry) begun = true end
                local note = { act = "copy", from_sequence = from.no, from = item.k, to_sequence = seq.no, to = item.to, print = item.snap.print }
                ctx:atOnce(function()
                    if item.old then
                        local gone = { act = "move", sequence = seq.no, k = item.to, to_sequence = away.no, to = free * 1000, print = item.old.print }
                        table.insert(entry.items, gone)
                        moveOne(ctx, { from = seq, k = item.to, into = away, to = free * 1000, item = gone })
                        free = free + 1
                    end
                    table.insert(entry.items, note)
                    copyCue(ctx, Cue.address(from, item.k), item.h, Cue.address(seq, item.to), false, true)
                end)
                at = at + (item.old and 2 or 1)
                ctx:pause()
                local h = Cue.find(seq, item.to)
                local now = h and Cue.snapshot(ctx, h) or nil
                if now then note.print, note.done = now.print, true end
                local fine, details = false, nil
                if now then fine, details = sameCue(ctx, item.snap, now) end
                if not fine then
                    fail("not_applied", "MA3 said OK, but cue " .. cueText(item.to) .. " is not the same as cue " .. cueText(item.k)
                        .. ". The change can be undone.")
                end
                if details then
                    ctx:warn("Cue " .. cueText(item.to) .. " holds the same values, but not every detail of them (for example a recipe, or times per fixture).")
                end
            end
        end)
        ctx.cleaning = true -- only the log and the answer are missing
        if not begun then error(err, 0) end
        Log.close(ctx, entry, ok, err)
        out.change_id, out.prints = entry.id, Json.array({})
        for i, item in ipairs(items) do out.prints[i] = { k = item.to } end
        return out
    end)

    -- Moves and copies are undone by moving: a copy goes to the backup sequence, and everything else back.
    Thing.undo.order = function(ctx, change, a)
        local seq = Seq.resolve(ctx, change.sequence)
        local find, moves, newer, does = finder(ctx, seq), {}, {}, Json.array({})
        local there = {} -- { ["1 2000"] = whether there is such a cue by then }
        local function is(s, k)
            local v = there[s.no .. " " .. k]
            if v == nil then v = Cue.find(s, k) ~= nil end
            return v
        end
        checkEditable(seq, -1)
        local away, free
        local unclear = change.state == "started"
        for i = #(change.items or {}), 1, -1 do
            local item = change.items[i]
            local now, k = find(item.to_sequence), math.floor(item.to)
            local h = Cue.find(now, k)
            local snap = h and Cue.snapshot(ctx, h) or nil
            local mine = snap and snap.print.props == item.print.props and snap.print.values == item.print.values
            -- Of an interrupted change nobody knows how far it got. What is not there was not done.
            if item.done or (mine and unclear) then
                local where = "cue " .. cueText(k) .. " in sequence " .. now.no
                if not snap then
                    fail("changed", "There is no " .. where .. " any more, so this cannot be undone. Nothing was changed. Read the sequence.")
                elseif not mine then
                    newer[#newer + 1] = where
                end
                local m = { from = now, k = k, snap = snap, known = item.known }
                if item.act == "move" then
                    m.into, m.to = find(item.sequence), math.floor(item.k)
                    does[#does + 1] = now.no == m.into.no and "move cue " .. cueText(k) .. " back to " .. cueText(m.to) or "bring cue "
                        .. cueText(m.to) .. " of sequence " .. m.into.no .. " back"
                else
                    if not away then
                        away, free = Backup.sequence(ctx), 1
                        if not a.dry_run then
                            ctx:openUndo("MCP: undo " .. change.id)
                            away, free = putAwayTo(ctx)
                        end
                    end
                    m.into, m.to, free = away or { no = 0 }, free * 1000, free + 1
                    does[#does + 1] = "take away " .. where
                end
                if m.into.no > 0 and m.into.no ~= (away and away.no) and is(m.into, m.to) then
                    fail("occupied", "There is another cue " .. cueText(m.to) .. " in sequence " .. m.into.no .. " by now, so cue " .. cueText(k)
                        .. " cannot go back. Nothing was changed.")
                end
                there[now.no .. " " .. k], there[m.into.no .. " " .. m.to] = false, true
                checkEditable(seq, now.no == seq.no and k or m.to)
                moves[#moves + 1] = m
            end
        end
        local problem
        if unclear then
            problem = "This change was interrupted, so it is not known how far it got. Look at the sequence; override=True takes back what is there of it."
        end
        if #newer > 0 then
            problem = "Somebody changed " .. table.concat(newer, ", ")
                .. " since then. Nothing was undone. Read the cue; override=True goes on with it as it is now."
        end
        if #moves == 0 then fail("cannot_undo", "Nothing of this change is there to be undone.") end
        local steps = {}
        for _, m in ipairs(moves) do
            local s = { out = m.from.no == seq.no and m.k or nil, into = m.into.no == seq.no and m.to or nil, snap = m.snap }
            if s.out or s.into then steps[#steps + 1] = s end
        end
        local out = answer(ctx, seq, steps, Book.open(ctx, seq))
        out.summary, out.does = change.summary, does
        if a.dry_run then
            out.dry_run, out.would_stop, out.live_effect = true, not a.override and problem or nil, effectOf(ctx, seq, steps)
            return out
        end
        if problem and not a.override then fail(unclear and "interrupted" or "changed", problem) end
        local entry = moveAll(ctx, seq, moves, { allow_live = a.allow_live, summary = undoneText(change.summary), undo_of = change.id })
        out.undone, out.change_id, out.prints = change.id, entry.id, Json.array({})
        for _, m in ipairs(moves) do
            if m.from.no == seq.no then table.insert(out.prints, { k = m.k }) end
            if m.into.no == seq.no then table.insert(out.prints, { k = m.to }) end
        end
        for _, m in ipairs(moves) do
            if change.by == ctx.clientId and m.known and m.into.no == seq.no and m.after and sameCue(ctx, m.snap, m.after) then
                table.insert(out.prints, { k = m.to, print = { props = m.after.print.props, values = m.known.values and m.after.print.values or nil } })
            end
        end
        return out
    end

    -- Stops the undo of an older change to a cue when the cue has another number by now, or its sequence was
    -- deleted: the number can belong to another cue.
    function Thing.moved(ctx, change, seq)
        local numbers, shared, list = {}, {}, Log.newest(ctx, nil, change.id)
        for _, s in ipairs(sharing(ctx, seq)) do shared[s.no] = true end
        for _, t in ipairs(change.targets or {}) do numbers[math.floor(t.k)] = true end
        for _, name in ipairs({ "written", "taken_back", "to_take_back" }) do
            for _, w in ipairs(change[name] or {}) do numbers[math.floor(w.k)] = true end
        end
        for k in pairs(numbers) do
            local at, away, by, lost = k, nil, nil, false -- away: the sequence it was put away to
            for i = #list - 1, 1, -1 do
                local e = list[i]
                if e.kind == "sequence" and shared[math.floor(e.sequence)] and (e.state == "done" or e.state == "started") then
                    lost, by = e.action == "delete" or not e.undo_of, e.id
                end
                for _, item in ipairs(e.kind == "order" and e.items or {}) do
                    local from, into = math.floor(item.sequence or 0), math.floor(item.to_sequence)
                    local here = item.act == "move" and item.k == at and (away and from == away or not away and shared[from])
                    if here and not item.done and e.state == "started" then
                        fail("interrupted", "Change " .. e.id .. " that moves cue " .. cueText(k)
                            .. " was interrupted, so it is not known which cue this is now. Nothing was undone. Undo that change first.")
                    elseif here and item.done then
                        at, away, by = math.floor(item.to), not shared[into] and into or nil, e.id
                    end
                end
            end
            if lost then
                fail("moved", "Sequence " .. seq.no .. " was deleted or created again since then, by change " .. by
                    .. ". So this cannot be undone. Nothing was changed.")
            elseif at ~= k or away then
                fail("moved", "Cue " .. cueText(k) .. (away and " was put away" or " is cue " .. cueText(at) .. " now") .. ", because of change " .. by
                    .. ". So this would hit another cue, and nothing was undone. Undo change " .. by .. " first.")
            end
        end
    end

    -- ---- sequences as a whole

    -- What can be set, with its values. "quiet": it does not change what is on stage now.
    local YESNO = { "Yes", "No" }
    local SCALE = { "One" }
    for i = 1, 8 do table.insert(SCALE, "Mul" .. (1 << i)) table.insert(SCALE, "Div" .. (1 << i)) end
    local function master(name, count, more) return { pattern = "^" .. name .. "(%d+)$", name = name, count = count, more or "None", "None" } end
    local SETTINGS = {
        tracking = { "Tracking", YESNO }, wrap_around = { "WrapAround", YESNO }, release_first_cue = { "ReleaseFirstCue", YESNO },
        restart_mode = { "RestartMode", { "First Cue", "Current Cue", "Next Cue" }, quiet = true },
        priority = { "Priority", { "Super", "Swap", "HTP", "Highest", "High", "LTP", "Low", "Lowest" } }, soft_ltp = { "SoftLTP", YESNO },
        off_when_overridden = { "OffWhenOverridden", YESNO }, auto_stomp = { "AutoStomp", YESNO },
        auto_start = { "AutoStart", YESNO, quiet = true }, auto_stop = { "AutoStop", YESNO }, auto_fix = { "AutoFix", YESNO, quiet = true },
        master_go = { "MasterGoMode", { "None", "Go", "On", "Top" } },
        swap_protect = { "SwapProtect", YESNO }, kill_protect = { "KillProtect", YESNO, quiet = true },
        speed_master = { "SpeedMaster", master("Speed", 15, "BPM") }, rate_master = { "RateMaster", master("Speed", 15) },
        playback_master = { "PlaybackMaster", master("Playback", 50) },
        speed_scale = { "SpeedScale", SCALE }, rate_scale = { "RateScale", SCALE }, speed_from_rate = { "SpeedFromRate", YESNO },
        use_executor_time = { "UseExecutorTime", YESNO }, include_link_last_go = { "IncludeLinkLastGo", YESNO, quiet = true },
        xfade_mode = { "XFadeMode", { "AB", "Split" } }, xfade_reload = { "XFadeReload", YESNO },
        cue_command = { "CueCommand", { "Enabled", "Force No", "Force Yes" }, quiet = true },
        mib = { "SequMIB", { "Enabled", "Never", "Force Early", "Force UponGo", "Force Late" } },
        mib_mode = { "SequMIBMode", { "None", "Early", "UponGo", "Late" } }, auto_prepos = { "AutoPrePos", YESNO },
        prefer_cue_appearance = { "PreferCueAppearance", YESNO, quiet = true }, note = { "Note", quiet = true },
    }

    local function choices(setting)
        local values = setting[2]
        if not values then return "a text" end
        local text = table.concat(values, ", ")
        return values.pattern and values[1] .. (values[1] ~= "None" and ", None" or "") .. ", " .. values.name .. "1 to " .. values.name .. values.count or text
    end

    -- What was asked for as { [property] = value for the command }, and whether that can change the stage.
    local function checkSettings(settings)
        local out, live = {}, false
        for _, name in ipairs(sortedKeys(settings or {})) do
            local setting, v = SETTINGS[name], settings[name]
            if not setting then
                fail("bad_argument", "\"" .. tostring(name) .. "\" is not one of the settings: " .. table.concat(sortedKeys(SETTINGS), ", ")
                    .. ". Nothing was changed.")
            end
            local values, found = setting[2], nil
            if v == true then v = "Yes" elseif v == false then v = "No" elseif type(v) == "number" then v = plain(v) end
            v = trim(tostring(v))
            if not values then
                found = v:gsub("[" .. CONTROL .. "]", " ")
                if found:find('["$]') then fail("bad_argument", "Quotes and $ are not possible in a note.") end
            else
                local wanted = lower(v):gsub(" ", "")
                for _, value in ipairs(values) do if lower(value):gsub(" ", "") == wanted then found = value end end
                local n = values.pattern and tonumber(wanted:match(lower(values.pattern)))
                if n and n >= 1 and n <= values.count then found = values.name .. math.floor(n) end
            end
            if not found then fail("bad_argument", name .. " can be " .. choices(setting) .. ". It cannot be \"" .. v .. "\". Nothing was changed.") end
            out[setting[1]], live = found, live or not setting.quiet
        end
        return out, live
    end

    local function settingsOf(h)
        local out = {}
        for name, setting in pairs(SETTINGS) do
            local v = Obj.text(h, setting[1])
            if v and v ~= "" then out[name] = v end
        end
        return out
    end

    -- MA3 gives a second sequence with the same name another one: "Main#2".
    local function checkName(ctx, no, name)
        local clean = cleanName(name)
        if name ~= nil and not clean then fail("bad_argument", "This name is empty, or the console does not take any of its characters.") end
        for _, h in ipairs(clean and Obj.children(Seq.pool(ctx)) or {}) do
            if Obj.no(h) ~= no and lower(Obj.name(h) or "") == lower(clean) then
                fail("occupied", "Sequence " .. tostring(Obj.no(h)) .. " is already called \"" .. clean .. "\". Nothing was changed. Choose another name.")
            end
        end
        if Backup.named(clean) then
            fail("bad_argument", "This name is for the backups. Nothing was changed.")
        end
        return clean
    end

    local function checkSequence(seq)
        checkEditable(seq, -1)
        if Backup.named(seq.name) then
            fail("bad_argument", "Sequence " .. seq.no .. " is the backup of a sequence that was deleted here. Nothing was changed.")
        end
    end

    -- Everything about a sequence but its name, as a short text to compare. Also the cues as { k, print }.
    local function printOfSequence(ctx, h)
        local hash, cues, off = Hash.new(), Json.array({}), Obj.first(h)
        Hash.add(hash, Json.encode(settingsOf(h)))
        if off then Hash.add(hash, tostring(Obj.text(off, "TrigType")) .. tostring(Obj.time(off, "TrigTime"))) end
        for i, c in ipairs(Seq.cues({ h = h })) do
            local snap = Cue.snapshot(ctx, c.h)
            cues[i] = { k = c.k, print = snap.print, snap = snap }
            Hash.add(hash, c.k .. " " .. snap.print.props .. " " .. snap.print.values .. "\n")
        end
        return Hash.text(hash), cues
    end

    -- What uses a sequence: its executors, sequences with the same cues, and other objects as texts.
    local function usersOf(ctx, seq)
        local executors, others = Json.array({}), Json.array({})
        local ok, list = pcall(function() return seq.h:GetReferences() end)
        for _, h in ipairs(ok and type(list) == "table" and list or {}) do
            local class = Obj.class(h)
            if class == "Executor" then
                local page = Obj.parent(h)
                executors[#executors + 1] = "Page " .. tostring(page and Obj.no(page)) .. "." .. tostring(Obj.no(h))
            elseif class ~= "Output" and class ~= "Sequence" then
                others[#others + 1] = tostring(class) .. " " .. tostring(Obj.no(h) or "") .. (Obj.name(h) and " \"" .. Obj.name(h) .. "\"" or "")
            end
        end
        for i, s in ipairs(sharing(ctx, seq)) do if i > 1 then others[#others + 1] = "Sequence " .. s.no .. " (it has the same cues)" end end
        if not ok then others[#others + 1] = "something that the console does not tell" end
        table.sort(executors)
        return executors, others
    end

    -- Copies a sequence to a free number and compares the two. Unlike the copy of a single cue this is safe, with
    -- all cues and settings.
    local function copySequence(ctx, from, no, name)
        ctx:cmd("Copy Sequence " .. from.no .. " At Sequence " .. no .. " /NoConfirmation", true)
        local h
        ctx:waitFor(1, function() h = Seq.find(ctx, no) return h ~= nil end)
        if not h then fail("not_applied", "MA3 said OK, but there is no copy of sequence " .. from.no .. ".") end
        if name then Thing.set(ctx, "Sequence " .. no, h, "Name", name) end
        local print = printOfSequence(ctx, h)
        if print ~= printOfSequence(ctx, from.h) then fail("not_applied", "The copy of sequence " .. from.no .. " is not the same as the original.") end
        return h, print
    end

    -- The next free number behind the last sequence, below the backups.
    local function freeNumber(ctx)
        local last, taken = 0, {}
        for _, h in ipairs(Obj.children(Seq.pool(ctx))) do
            local no = Obj.no(h) or 0
            taken[no] = true
            if no < BACKUP_SEQUENCE_FIRST then last = math.max(last, no) end
        end
        if last + 1 < BACKUP_SEQUENCE_FIRST then return math.floor(last + 1) end
        for no = 1, BACKUP_SEQUENCE_FIRST - 1 do if not taken[no] then return no end end
        fail("occupied", "There is no free sequence number below " .. BACKUP_SEQUENCE_FIRST .. ".")
    end

    operation("seq.create", "program", "creating the sequence", function(ctx, a)
        local no = integer(a.sequence, "The sequence number", 0, 999999, 0)
        if no == 0 then no = freeNumber(ctx) end
        local old = Seq.find(ctx, no)
        if old then
            fail("occupied", "Sequence " .. no .. " exists already" .. (Obj.name(old) and " (" .. Obj.name(old) .. ")" or "")
                .. ". Nothing was changed. Choose another number, or 0 for the next free one.")
        end
        local from, name, values = a.copy_from and Seq.resolve(ctx, a.copy_from) or nil, checkName(ctx, no, a.name), checkSettings(a.settings)
        if from then name = name or checkName(ctx, no, (from.name or "Sequence " .. from.no) .. " copy") end
        local out = { sequence = no, sequence_name = name, copy_of = from and from.no or nil, cue_count = from and #Seq.cues(from) or 0 }
        if a.dry_run then out.dry_run = true return out end
        local entry = { kind = "sequence", action = "create", sequence = no, summary = "Created sequence " .. no .. (name and " (" .. name
            .. ")" or "") .. (from and " as a copy of sequence " .. from.no or "") }
        local h
        Thing.change(ctx, entry, function()
            if from then
                h = copySequence(ctx, from, no, name)
            else
                -- Store Sequence would take along what is active in the programmer.
                ctx:check()
                Station.check()
                ctx.touched = true
                pcall(function() Seq.pool(ctx):Create(no, "Sequence", ctx.undo) end)
                ctx:waitFor(0.5, function() h = Seq.find(ctx, no) return h ~= nil end)
                if not h then fail("not_applied", "MA3 did not create sequence " .. no .. ".") end
                if name then Thing.set(ctx, "Sequence " .. no, h, "Name", name) end
            end
            for _, property in ipairs(sortedKeys(values)) do Thing.set(ctx, "Sequence " .. no, h, property, values[property]) end
            entry.name, entry.print = Obj.name(h), printOfSequence(ctx, h)
        end)
        out.sequence_name, out.settings, out.change_id = Obj.name(h), settingsOf(h), entry.id
        out.cue_count = #Seq.cues({ h = h })
        return out
    end)

    -- What a change of these properties does to the cues: the numbers of those that look different, and a sentence
    -- when a running sequence is one of them.
    local function effectOfSettings(ctx, seq, values, live)
        local text, later
        for i, s in ipairs(sharing(ctx, seq)) do
            -- Tracking belongs to the cues, so it counts for all sequences with the same ones.
            if live and not text and (i == 1 or values.Tracking) and Seq.playing(ctx, s, i > 1) then
                text = "Sequence " .. s.no .. " is running, and this setting counts at once"
            end
        end
        if values.Tracking or values.ReleaseFirstCue then
            local before = Book.open(ctx, seq)
            local after, channels = Book.with(before, -1, nil), {}
            if values.Tracking then after.tracks = values.Tracking == "Yes" end
            if values.ReleaseFirstCue then after.first = values.ReleaseFirstCue == "Yes" end
            if after.tracks ~= before.tracks then
                for _, page in ipairs(before.pages) do
                    Book.rows(ctx, before, page.k)
                    for _, p in ipairs(page.parts) do for ui in pairs(p.rows) do channels[ui] = true end ctx:work(p.count // 4) end
                end
            end
            later = changedCues(ctx, before, after, {}, channels)
        end
        return text, later
    end

    operation("seq.set", "program", "the settings of the sequence", function(ctx, a)
        local seq = Seq.resolve(ctx, a.sequence)
        checkSequence(seq)
        local values, live = checkSettings(a.settings)
        local name = checkName(ctx, seq.no, a.name)
        if name then values.Name = name end
        local out, changes = sequenceHead(seq), {}
        for property, v in pairs(values) do if (Obj.text(seq.h, property) or "") ~= v then changes[property] = v end end
        if next(values) == nil then
            if not a.dry_run then fail("bad_argument", "There is nothing to change: no name and no settings were given.") end
            out.dry_run, out.settings, out.choices = true, settingsOf(seq.h), {}
            for key, setting in pairs(SETTINGS) do out.choices[key] = choices(setting) end
            return out
        end
        out.set = Json.array({})
        for i, property in ipairs(sortedKeys(changes)) do out.set[i] = property .. ": " .. tostring(Obj.text(seq.h, property) or "") .. " -> "
            .. changes[property] end
        local quiet = true
        for _, setting in pairs(SETTINGS) do if changes[setting[1]] and not setting.quiet then quiet = false end end
        local text, later = effectOfSettings(ctx, seq, changes, live and not quiet)
        out.tracks_into = later
        if a.dry_run then
            out.dry_run, out.live_effect = true, text
            return out
        end
        if next(changes) == nil then out.unchanged = true return out end
        Stage.permit(ctx, text, a.allow_live)
        local _, id = Thing.setAll(ctx, "Set " .. table.concat(out.set, ", ") .. " of sequence " .. seq.no,
            { { address = "Sequence " .. seq.no, h = seq.h, values = changes } }, { kind = "sequence_settings" })
        out.sequence_name, out.settings, out.change_id = Obj.name(seq.h), settingsOf(seq.h), id
        return out
    end)

    Thing.undo.sequence_settings = function(ctx, change, a)
        local item = change.items and change.items[1]
        local seq = Seq.resolve(ctx, tonumber(tostring(item and item.address):match("%d+")))
        checkSequence(seq)
        local quiet, values = true, {}
        for _, setting in pairs(SETTINGS) do
            local was = (item.after or {})[setting[1]] and item.before[setting[1]]
            if was and was ~= Obj.text(seq.h, setting[1]) then values[setting[1]], quiet = was, quiet and setting.quiet or false end
        end
        local text, later = effectOfSettings(ctx, seq, values, not quiet)
        if not a.dry_run then Stage.permit(ctx, text, a.allow_live) end
        local out = Thing.undo.props(ctx, change, a)
        out.tracks_into = later
        if a.dry_run then out.live_effect = text end
        return out
    end

    -- Deletes a sequence, after it was copied to a free number of the backups.   more: fields for the change log
    local function deleteSequence(ctx, seq, a, more)
        local print, cues = printOfSequence(ctx, seq.h)
        local executors, others = usersOf(ctx, seq)
        local problem
        if #executors + #others > 0 then
            local all = {}
            for _, list in ipairs({ executors, others }) do for _, text in ipairs(list) do all[#all + 1] = text end end
            problem = { code = "in_use", message = "Sequence " .. seq.no .. " is used by " .. table.concat(all, ", ")
                .. ". Nothing was deleted. override=True deletes it all the same." }
        end
        for _, c in ipairs(cues) do
            if problem or more.undo_of then break end
            problem = Cue.guard(seq, c.k, c.snap, a.seen and a.seen[tostring(c.k)], false, "props", true)
        end
        if more.expect and more.expect ~= print then
            problem = { code = "changed", message = "Somebody changed sequence " .. seq.no
                .. " since then. Nothing was undone. Read it; override=True takes it away all the same." }
        end
        local out = sequenceHead(seq)
        out.cue_count, out.executors, out.used_by = #cues, #executors > 0 and executors or nil, #others > 0 and others or nil
        out.named_in_commands = mentions(ctx, seq)
        local live = Seq.playing(ctx, seq) and "Sequence " .. seq.no .. " is running, and deleting it switches it off" or nil
        if a.dry_run then
            out.dry_run, out.would_stop, out.live_effect = true, not a.override and problem and problem.message or live, live
            return out
        end
        if problem and not a.override then fail(problem.code, problem.message) end
        Stage.keep(live)
        local free
        for no = BACKUP_SEQUENCE_FIRST, BACKUP_SEQUENCE_LAST do if not Seq.find(ctx, no) then free = no break end end
        if not free then
            fail("backup_failed", "There is no free sequence number for the backup (9900 to 9999). Nothing was deleted. The operator can delete old ones.")
        end
        local entry = { kind = "sequence", action = "delete", sequence = seq.no, name = seq.name, executors = executors, others = others }
        for key, v in pairs(more) do entry[key] = v end
        entry.expect = nil
        Thing.change(ctx, entry, function()
            local _, copied = copySequence(ctx, seq, free, Backup.COPY .. seq.no .. os.date(" %Y-%m-%d %H%M%S ") .. free)
            entry.backup = { sequence = free, print = copied }
            ctx:hold(function()
                if not Obj.alive(seq.h) or Seq.find(ctx, seq.no) == nil then fail("changed", "Somebody deleted sequence " .. seq.no .. " just now.") end
                Stage.keep(Seq.runs(seq.h) and "Sequence " .. seq.no .. " was started just now" or nil)
                if #cues ~= #Seq.cues(seq) then fail("changed", "Somebody changed sequence " .. seq.no .. " just now. It was not deleted.") end
                for _, c in ipairs(cues) do Cue.unchanged(ctx, seq, c.k, c.snap, #cues > 20 and "props" or nil) end
                ctx:cmd("Delete Sequence " .. seq.no .. " /NoConfirmation", true)
            end)
            if not ctx:waitFor(1, function() return Seq.find(ctx, seq.no) == nil end) then
                fail("not_applied", "MA3 said OK, but sequence " .. seq.no .. " is still there.")
            end
        end)
        if #others > 0 then ctx:warn("An undo brings the sequence and its executors back, but not the link to: " .. table.concat(others, ", ") .. ".") end
        out.deleted, out.change_id, out.backup, out.prints = true, entry.id, { sequence = free }, Json.array({})
        for i, c in ipairs(cues) do out.prints[i] = { k = c.k } end
        return out
    end

    operation("seq.delete", "program", "deleting the sequence", function(ctx, a)
        Preview.needClean()
        if integer(a.sequence, "The sequence number", 1, 999999) then a.sequence = math.floor(a.sequence) end -- never "the selected one"
        local seq = Seq.resolve(ctx, a.sequence)
        checkSequence(seq)
        return deleteSequence(ctx, seq, a, { summary = "Deleted sequence " .. seq.no .. (seq.name and " (" .. seq.name .. ")" or "") })
    end)

    Thing.undo.sequence = function(ctx, change, a)
        local no = math.floor(change.sequence)
        if change.action == "create" then
            local seq = Seq.resolve(ctx, no)
            checkSequence(seq)
            local out = deleteSequence(ctx, seq, a, { summary = undoneText(change.summary), undo_of = change.id, expect = change.print or "?" })
            out.summary, out.does, out.undone = change.summary, Json.array({ "delete sequence " .. no }), not a.dry_run and change.id or nil
            return out
        end
        local b = change.backup and { no = math.floor(change.backup.sequence) }
        b = b and { no = b.no, h = Seq.find(ctx, b.no) }
        if Seq.find(ctx, no) then
            fail("occupied", "There is a sequence " .. no .. " again" .. (change.state == "done" and "" or ", because it was not deleted")
                .. ". Nothing was changed.")
        end
        if not b or not b.h or printOfSequence(ctx, b.h) ~= change.backup.print then
            fail("no_backup", "The backup of sequence " .. no .. (b and " (sequence " .. b.no .. ")" or "")
                .. " is gone or was changed, so it cannot be brought back. It also changes together with a group or preset that it uses: "
                .. "when one of them was changed or deleted later, undo that first.")
        end
        -- MA3 does not let two sequences have the same name.
        local name, taken, n = change.name, {}, 2
        for _, h in ipairs(Obj.children(Seq.pool(ctx))) do taken[lower(Obj.name(h) or "")] = Obj.no(h) end
        if name and taken[lower(name)] then
            while taken[lower(name .. "#" .. n)] do n = n + 1 end
            ctx:warn("Sequence " .. taken[lower(name)] .. " is called \"" .. name .. "\" now, so this one gets the name \"" .. name .. "#" .. n .. "\".")
            name = name .. "#" .. n
        end
        local out, does = { sequence = no, sequence_name = name, summary = change.summary }, Json.array({ "bring sequence " .. no
            .. " back from sequence " .. b.no })
        out.does = does
        for _, address in ipairs(change.executors or {}) do
            does[#does + 1] = Obj.at(address) and "leave " .. address .. " as it is, because something else is on it" or "put it on " .. address .. " again"
        end
        if a.dry_run then out.dry_run = true return out end
        local entry, h = { kind = "sequence", action = "create", sequence = no, undo_of = change.id, summary = undoneText(change.summary) }, nil
        Thing.change(ctx, entry, function()
            local print
            h, print = copySequence(ctx, b, no, name)
            entry.name, entry.print = Obj.name(h), print
            for _, address in ipairs(change.executors or {}) do
                if address:match("^Page %d+%.%d+$") and not Obj.at(address) then
                    ctx:cmd("Assign Sequence " .. no .. " At " .. address .. " /NoConfirmation", true)
                    ctx:pause()
                    local exec = Obj.at(address)
                    local target = exec and assignedTo(exec)
                    if not target or Obj.no(target) ~= no then
                        fail("not_applied", "MA3 said OK, but " .. address .. " does not hold sequence " .. no .. ".")
                    end
                end
            end
        end)
        if #(change.executors or {}) > 0 then ctx:warn("The executors have the sequence again, but in the default size and with the default buttons and faders.") end
        if #(change.others or {}) > 0 then
            ctx:warn("These had to do with the sequence and are not linked to it again: " .. table.concat(change.others, ", ") .. ".")
        end
        out.undone, out.change_id = change.id, entry.id
        return out
    end
end)() end
-- end sequences


-- ---- cloning ------------------------------------------------------------------

-- begin clone
do
local function cloning() -- a function has 200 local names of its own, and the file has used up most of its
    -- Clone gives fixtures the same values as others in groups, worlds, presets and cues. MA3 answers OK whatever
    -- happens, so everything is read before and afterwards. A "box" is one object that can hold values:
    --   { kind = "group", "world", "preset" or "cue", key = "Sequence 1 Cue 2 Part 0", h, address, name,
    --     set = { [patch index] = true } for groups and worlds, rows = values as Value.read makes them for the others,
    --     types = { [channel] = true } for what a preset holds for all fixtures of a type,
    --     groups, presets = what its recipes use, by address,  number, or pool and number, or seq, k and part }
    local OPTION = { MergeLowPriority = true, MergeHighPriority = true, Overwrite = true }
    local MANY = 150         -- fixtures on each side of one command
    local MOST = 1000        -- fixtures in one clone
    local LISTED = 100       -- objects of each kind in an answer
    local POOLS = { group = "Groups", world = "Worlds" }

    -- "a, b, c and 7 more"
    local function some(list)
        return table.concat(list, ", ", 1, math.min(#list, 10)) .. (#list > 10 and " and " .. #list - 10 .. " more" or "")
    end

    local function pool(ctx, name)
        local all = Obj.parent(Seq.pool(ctx))
        return Obj.children(all and Obj.field(all, name) or nil)
    end

    -- ---- which fixtures ----

    local function members(h) return Selection.members(h) or {} end

    -- All fixtures with an ID, by that ID.
    local function byId(ctx)
        if not ctx.byId then
            ctx.byId = {}
            for sf = 0, Fixture.count() do
                local fid = Fixture.info(ctx, sf).fid
                if fid then ctx.byId[#ctx.byId + 1] = { fid = fid, sf = sf } end
                ctx:work(5)
            end
            table.sort(ctx.byId, function(a, b) return a.fid < b.fid end)
        end
        return ctx.byId
    end

    -- The patch indices of a selection, in its order. This only reads, so it needs no programmer.
    local function fixturesOf(ctx, text, what)
        local out, has = {}, {}
        for _, t in ipairs(Selection.parse(text)) do
            local found, from, to = {}, t.text:match("^%a+ (%d+) Thru ?(%d*)$")
            if t.kind == "Group" then
                local name = t.text:match('^Group "(.*)"$')
                local low, high = tonumber(from or t.number), from and (tonumber(to) or math.huge) or tonumber(t.number)
                local hits = 0
                for _, h in ipairs(pool(ctx, "Groups")) do
                    local no = Obj.no(h)
                    if name and lower(Obj.name(h) or "") == lower(name) or not name and low and no and no >= low and no <= high then
                        for _, m in ipairs(members(h)) do found[#found + 1] = m.sf end
                        hits = hits + 1
                    end
                end
                if name and hits > 1 then fail("ambiguous", "Several groups are called \"" .. name .. "\". Use the number.") end
            elseif from then
                local low, high = tonumber(from), tonumber(to) or math.huge
                for _, f in ipairs(byId(ctx)) do
                    if f.fid >= math.min(low, high) and f.fid <= math.max(low, high) then table.insert(found, low > high and 1 or #found + 1, f.sf) end
                end
            elseif t.number and not t.number:find(".", 1, true) then
                found[1] = Fixture.find(t.number)
            else
                fail("bad_argument", "Use the IDs of whole fixtures or groups for the " .. what .. ", not " .. t.text .. ". Cells come along with their fixture.")
            end
            if #found == 0 then fail("not_found", "There are no fixtures in " .. t.text .. ".") end
            for _, sf in ipairs(found) do
                if not Fixture.info(ctx, sf).fid then
                    fail("not_supported", t.text .. " contains " .. tostring(Fixture.label(Fixture.info(ctx, sf)))
                        .. ", which is no whole fixture with an ID. Name the fixtures by their IDs.")
                end
                if t.op == "-" then has[sf] = nil elseif not has[sf] then has[sf], out[#out + 1] = true, sf end
            end
            if t.op == "-" then
                local left = {}
                for _, sf in ipairs(out) do if has[sf] then left[#left + 1] = sf end end
                out = left
            end
        end
        if #out == 0 then fail("bad_argument", "The " .. what .. " has no fixtures in it.") end
        if #out > MOST then fail("bad_argument", "The " .. what .. " has " .. #out .. " fixtures. At most " .. MOST .. " are possible in one call.") end
        return out
    end

    -- The channels of a fixture with everything in it: { at = { ["1.Dimmer"] = channel }, named = { Dimmer = channel } },
    -- the first number is the cell.
    local function channelsIn(ctx, sf)
        local out = { at = {}, named = {}, text = {} }
        local function add(i, path)
            for _, ui in ipairs(Channel.list(ctx, i)) do
                local a = Channel.info(ctx, ui).attribute
                out.at[path .. a], out.named[a] = ui, out.named[a] or ui
            end
            for n, child in ipairs(Fixture.children(ctx, i)) do add(child, path .. n .. ".") end
            ctx:work(10)
        end
        add(sf, "")
        out.type = Obj.shown(GetSubfixture(sf), "FixtureType") or "?"
        out.text = table.concat(sortedKeys(out.at), " ")
        return out
    end

    -- Who gets the values of whom. MA3 goes through both selections in their order, and starts again with the first
    -- source when there are more targets.
    --   pairs: { { from, to } };  from: { [channel of a target] = channel of its source, or false }
    --   to:    { [channel of a source] = { channels of targets } };  guess: channels where MA3 converts the values
    local function pair(ctx, a)
        local c = { source = fixturesOf(ctx, a.source, "source"), target = fixturesOf(ctx, a.target, "target"), pairs = {}, from = {}, to = {}, guess = {},
            types = Json.array({}), mode = a.mode or "MergeLowPriority", alone = a.no_dependencies or false }
        if not OPTION[c.mode] then fail("bad_argument", "The mode must be MergeLowPriority, MergeHighPriority or Overwrite.") end
        if #c.source > #c.target then
            fail("bad_argument", #c.source .. " fixtures cannot be cloned to " .. #c.target .. ": the last " .. #c.source - #c.target
                .. " would have no target. Name as many targets as sources, or more.")
        end
        local function setIn(list)
            local set = {}
            for _, sf in ipairs(list) do set[sf] = true end
            return Fixture.family(ctx, set)
        end
        local sources = setIn(c.source)
        for sf in pairs(setIn(c.target)) do
            if sources[sf] then
                fail("bad_argument", "Fixture " .. tostring(Fixture.label(Fixture.info(ctx, sf))) .. " is in the source and in the target. They must not overlap.")
            end
        end
        local layouts, seen = {}, {}
        for i, to in ipairs(c.target) do
            local from = c.source[(i - 1) % #c.source + 1]
            layouts[from] = layouts[from] or channelsIn(ctx, from)
            local s, t = layouts[from], channelsIn(ctx, to)
            local same = s.type == t.type and s.text == t.text
            c.pairs[i] = { from = from, to = to }
            for path, ui in pairs(t.at) do
                local source = s.at[path] or not same and s.named[Channel.info(ctx, ui).attribute] or false
                c.from[ui], c.guess[ui] = source, not same or nil
                if source then
                    c.to[source] = c.to[source] or {}
                    table.insert(c.to[source], ui)
                end
            end
            local key = s.type .. " | " .. s.text .. " | " .. t.type .. " | " .. t.text
            if not same and not seen[key] then
                seen[key] = true
                local missing, extra = Json.array({}), Json.array({})
                for _, name in ipairs(sortedKeys(s.named)) do if not t.named[name] then missing[#missing + 1] = name end end
                for _, name in ipairs(sortedKeys(t.named)) do if not s.named[name] then extra[#extra + 1] = name end end
                table.insert(c.types, { from = Fixture.label(Fixture.info(ctx, from)), to = Fixture.label(Fixture.info(ctx, to)), from_type = s.type, to_type = t.type,
                    target_does_not_have = missing, source_does_not_have = extra })
            end
        end
        return c
    end

    -- ---- which objects ----

    -- The objects of one kind: groups, worlds, sequences, or the presets of a pool.
    local function objects(ctx, kind, no)
        if kind == "cue" then return Obj.children(Seq.pool(ctx)) end
        for _, p in ipairs(kind == "preset" and Preset.pools() or {}) do if Obj.no(p) == no then return Obj.children(p) end end
        return kind == "preset" and {} or pool(ctx, POOLS[kind])
    end

    local function isBackup(kind, h)
        if kind == "cue" then return Backup.named(Obj.name(h)) end
        return kind ~= "world" and Backup.object(h)
    end

    -- "Sequence 1 Thru 5 + 8 + Sequence 9 Cue 2 + Preset 4 + Preset 2.1 + Group 3" as a list of
    -- { kind, pool, from, to, first, last }. MA3 answers OK for objects that do not exist, so each of them has to be there.
    local function scopeOf(ctx, text)
        local terms, kind, out = {}, nil, {}
        local help = " Examples: \"Sequence 1 Thru 5 + 8\", \"Sequence 9 Cue 2 Thru 4\", \"Preset 4 + Preset 2.1\", \"Group 3\"."
        local function add(k, no, from, to, first, last) terms[#terms + 1] = { kind = k, pool = no, from = from, to = to, first = first, last = last } end
        text = trim(text or "")
        if text:find("[^%w%s%.%+]") then fail("bad_argument", "Cannot read the scope \"" .. text .. "\"." .. help) end
        for piece in (text .. (text ~= "" and "+" or "")):gmatch("([^+]*)%+") do
            local s = lower(trim(piece)):gsub("%s+", " ")
            local word, rest = s:match("^(%a+) (.+)$")
            if word then kind, s = word, rest end
            local function range(t)
                local from, to = t:match("^(%d+) thru (%d+)$")
                from, to = from or t:match("^(%d+)$"), to or t:match("^(%d+)$")
                if not from or tonumber(from) > tonumber(to) then fail("bad_argument", "Cannot read \"" .. trim(piece) .. "\" in the scope." .. help) end
                return tonumber(from), tonumber(to)
            end
            if kind == "sequence" and s:find(" cue ", 1, true) then
                local no, first, last = s:match("^(%d+) cue ([%d%.]+)(.*)$")
                last = last == "" and first or last and last:match("^ thru ([%d%.]+)$")
                if not no or not tonumber(first) or not tonumber(last) then fail("bad_argument", "Cannot read \"" .. trim(piece) .. "\" in the scope." .. help) end
                add("cue", nil, tonumber(no), tonumber(no), round(tonumber(first) * 1000) // 1, round(tonumber(last) * 1000) // 1)
            elseif kind == "preset" and s:match("^%d+%.%d+$") then
                local p, no = s:match("^(%d+)%.(%d+)$")
                add("preset", tonumber(p), tonumber(no), tonumber(no))
            elseif kind == "preset" then
                local from, to = range(s)
                for _, p in ipairs(Preset.pools()) do if Obj.no(p) >= from and Obj.no(p) <= to and Obj.first(p) then add("preset", Obj.no(p), 1, math.huge) end end
                if #terms == 0 or terms[#terms].pool == nil or terms[#terms].pool < from then fail("not_found", "There is no preset in \"" .. trim(piece) .. "\".") end
            elseif kind == "sequence" then
                add("cue", nil, range(s))
            elseif kind == "group" or kind == "world" then
                add(kind, nil, range(s))
            else
                fail("bad_argument", "Cannot read \"" .. trim(piece) .. "\" in the scope." .. help)
            end
        end
        if text == "" then
            add("group", nil, 1, math.huge)
            add("world", nil, 1, math.huge)
            for _, p in ipairs(Preset.pools()) do if Obj.first(p) then add("preset", Obj.no(p), 1, math.huge) end end
            add("cue", nil, 1, math.huge)
        end
        -- The backups must stay as they are, or nothing that was done before could be undone.
        for _, t in ipairs(terms) do
            if t.kind == "preset" and t.to ~= math.huge then Preset.resolve(t.pool .. "." .. t.from) end
            local low, high
            local function close()
                if low then out[#out + 1] = { kind = t.kind, pool = t.pool, from = low, to = high, first = t.first, last = t.last } end
                low, high = nil, nil
            end
            local list, before, backups = {}, #out, 0
            for _, h in ipairs(objects(ctx, t.kind, t.pool)) do
                local no = Obj.no(h)
                if no and no >= t.from and no <= t.to then list[#list + 1] = { no = no, backup = isBackup(t.kind, h) } end
            end
            table.sort(list, function(a, b) return a.no < b.no end)
            for _, o in ipairs(list) do
                if o.backup then backups = backups + 1 close() else low, high = low or o.no, o.no end
            end
            if t.kind == "preset" and low and backups == 0 and t.to == math.huge then low, high = 1, math.huge end -- the whole pool
            close()
            if text ~= "" and #out == before then
                if backups > 0 then fail("backup", "There are only backups of this server in \"" .. text .. "\". They must stay as they are.") end
                fail("not_found", "There is no " .. (t.kind == "cue" and "sequence" or t.kind) .. " "
                    .. (t.kind == "preset" and "in pool " .. t.pool or t.from .. (t.to ~= t.from and " to " .. t.to or "")) .. " to clone in.")
            end
            if t.first then
                local any = false
                for _, q in ipairs(Seq.cues(Seq.resolve(ctx, t.from))) do any = any or q.k >= t.first and q.k <= t.last end
                if not any then fail("not_found", "Sequence " .. t.from .. " has no such cue: " .. cueText(t.first) .. ".") end
            end
        end
        return out
    end

    -- The same for the command line, behind If. The trap: MA3 says OK to "Preset 4.1 Thru 4.8" and does nothing.
    local function scopeText(terms)
        local out = {}
        for i, t in ipairs(terms) do
            if t.kind == "preset" then
                out[i] = "Preset " .. t.pool .. (t.to ~= math.huge and "." .. t.from .. (t.to ~= t.from and " Thru " .. t.to or "") or "")
            else
                out[i] = ({ cue = "Sequence ", group = "Group ", world = "World " })[t.kind] .. t.from .. (t.to ~= t.from and " Thru " .. t.to or "")
                    .. (t.first and " Cue " .. cueText(t.first) .. (t.last ~= t.first and " Thru " .. cueText(t.last) or "") or "")
            end
        end
        return table.concat(out, " + ")
    end

    local function has(list, no)
        for _, v in ipairs(list) do if v == no then return true end end
        return false
    end

    local function inScope(terms, box)
        for _, t in ipairs(terms) do
            if t.kind == box.kind and t.kind == "preset" then
                if t.pool == box.pool and box.number >= t.from and box.number <= t.to then return not box.backup end
            elseif t.kind == box.kind and (not t.first or box.k >= t.first and box.k <= t.last) then
                for _, no in ipairs(box.numbers) do if no >= t.from and no <= t.to then return not box.backup end end
            end
        end
        return false
    end

    -- The values in a preset or a part of a cue. wanted: only these channels, nil for all
    local function readRows(ctx, box, wanted)
        local ok, data = pcall(function() return GetPresetData(box.h, false, false) end)
        local n = 0
        box.rows, box.types = {}, {}
        for key, d in pairs(ok and type(data) == "table" and data or {}) do
            if type(key) == "number" and type(d) == "table" then
                local ui = tonumber(d.ui_channel_index) or key
                n = n + 1
                if not wanted or wanted[ui] ~= nil then
                    if box.kind == "preset" and d.selective == false then box.types[ui] = true else Value.read(box.rows, ui, d) end
                end
            end
        end
        ctx:work(20 + n)
        return n
    end

    -- Everything that a clone can reach, in this data pool. Of the backups only groups and presets are in it, with
    -- box.backup: something that was deleted here goes there, and cues can still use it.
    --   wanted: { [channel] = anything }
    local function readAll(ctx, wanted)
        local boxes = {}
        local function add(box)
            boxes[#boxes + 1] = box
            box.address, box.name = Obj.addr(box.h), Obj.name(box.h)
            return box
        end
        for _, kind in ipairs({ "group", "world" }) do
            for _, h in ipairs(pool(ctx, POOLS[kind])) do
                local no = Obj.no(h)
                if no then
                    local box = add({ kind = kind, h = h, numbers = { no }, key = (kind == "group" and "Group " or "World ") .. no, set = {},
                        backup = isBackup(kind, h) })
                    for _, m in ipairs(members(h)) do box.set[m.sf] = true end
                    ctx:work(20 + countKeys(box.set))
                end
            end
        end
        local function recipes(box)
            box.groups, box.presets = {}, {}
            for _, r in ipairs(Obj.children(box.h)) do
                local group, values = Obj.get(r, "Selection"), Obj.get(r, "Values")
                if Obj.is(group) then box.groups[Obj.addr(group) or ""] = true end
                if Obj.is(values) then box.presets[Obj.addr(values) or ""] = true end
            end
        end
        for _, p in ipairs(Preset.pools()) do
            for _, h in ipairs(Obj.children(p)) do
                if Obj.no(h) then
                    local box = add({ kind = "preset", h = h, pool = Obj.no(p), number = Obj.no(h), key = "Preset " .. Obj.no(p) .. "." .. Obj.no(h),
                        backup = isBackup("preset", h) })
                    readRows(ctx, box, wanted)
                    recipes(box)
                    box.forTypes = ({ global = true, universal = true })[lower(Obj.text(h, "PresetMode") or "")]
                end
            end
        end
        -- Sequences with the same cues are read once.
        local numbers = {}
        for _, h in ipairs(Obj.children(Seq.pool(ctx))) do
            local seq = { no = Obj.no(h), h = h, name = Obj.name(h) }
            local first = Obj.first(h)
            local address = first and Obj.addr(first) or ""
            if not seq.no or Backup.named(seq.name) then
                ctx:work(1)
            elseif numbers[address] then
                table.insert(numbers[address], seq.no)
            else
                numbers[address] = { seq.no }
                for _, c in ipairs(Seq.cues(seq)) do
                    for _, p in ipairs(Cue.parts(c.h)) do
                        local box = add({ kind = "cue", h = p.h, cue = c.h, seq = seq, k = c.k, part = p.no, numbers = numbers[address],
                            key = Cue.address(seq, c.k, p.no) })
                        box.name = Cue.name(c.h)
                        if readRows(ctx, box, wanted) == 0 and Cue.ownData(p.h) then box.unreadable = true end
                        recipes(box)
                    end
                end
            end
        end
        return boxes
    end

    -- ---- what it does ----

    -- What one object would be like afterwards: box.want = { [channel or patch index] = value, or false when it goes },
    -- and box.count. This is what onPC 2.5.1 was measured to do:
    --   MergeLowPriority:  a channel of the target that has anything in this part or preset stays as it is
    --   MergeHighPriority: the absolute and the relative value are replaced, each by itself
    --   Overwrite:         the target has exactly what the source has, also when that is nothing
    -- Every part of a cue is a world of its own. A Global or Universal preset stays as it is between fixtures of the
    -- same type, also where it has values for single ones.
    local function plan(ctx, c, box)
        local n = { source = 0, target = 0, add = 0, replace = 0, remove = 0, keep = 0, same = 0 }
        box.want, box.count = {}, n
        local over = c.mode == "Overwrite"
        local function up(key) n[key] = n[key] + 1 end
        if box.set then
            for _, p in ipairs(c.pairs) do
                local s, t = box.set[p.from], box.set[p.to]
                if s then up("source") end
                if t then up("target") end
                if s and t then up("same")
                elseif s then up("add") box.want[p.to] = true
                elseif t and over then up("remove") box.want[p.to] = false
                elseif t then up("keep") end
            end
            ctx:work(#c.pairs)
            return
        end
        local targets = {}
        for ui in pairs(box.rows) do
            local channel = math.floor(ui)
            if c.from[channel] ~= nil then targets[channel] = true end
            for _, to in ipairs(c.to[channel] or {}) do targets[to] = true end
        end
        for to in pairs(targets) do
            local from = c.from[to]
            local any = box.rows[to] or box.rows[to + Value.RELATIVE]
            for _, half in ipairs({ 0, Value.RELATIVE }) do
                local s, t = from and box.rows[from + half], box.rows[to + half]
                if s then up("source") end
                if t then up("target") end
                if box.forTypes and not c.guess[to] or from and box.types[from] or box.types[to] then
                    if t then up("keep") end
                elseif s and not c.guess[to] and t and Value.stored(s, t) and Value.stored(t, s) then up("same")
                elseif s and not t and (not any or c.mode ~= "MergeLowPriority") then up("add") box.want[to + half] = c.guess[to] and Book.unknown() or s
                elseif s and t and c.mode ~= "MergeLowPriority" then up("replace") box.want[to + half] = c.guess[to] and Book.unknown() or s
                elseif t and not s and over then up("remove") box.want[to + half] = false
                elseif s or t then up("keep") end
                if c.guess[to] then box.guessed = true end
            end
        end
        ctx:work(countKeys(box.rows))
    end

    -- Plans everything in the scope, and what comes along with it: presets of the source's values, and the groups
    -- and presets of recipes.
    local function planAll(ctx, c)
        local byAddress, todo = {}, {}
        for _, box in ipairs(c.boxes) do
            if box.address then byAddress[box.address] = box end
            if inScope(c.scope, box) then todo[#todo + 1] = box box.planned = true end
        end
        local function along(address)
            local box = byAddress[address]
            if box and not box.planned then box.planned, box.along = true, true todo[#todo + 1] = box end
        end
        local i = 1
        while todo[i] do
            local box = todo[i]
            plan(ctx, c, box)
            if box.rows and not c.alone then
                for ui, v in pairs(box.rows) do
                    if c.to[math.floor(ui)] then for address in pairs(Value.presets(v)) do along(address) end end
                end
                for address in pairs(box.groups) do along(address) end
                for address in pairs(box.presets) do along(address) end
            end
            i = i + 1
        end
        c.total = { source = 0, target = 0, add = 0, replace = 0, remove = 0, keep = 0, same = 0 }
        c.changes = 0
        for _, box in ipairs(todo) do
            for key, v in pairs(box.count) do c.total[key] = c.total[key] + v end
        end
        c.changes = c.total.add + c.total.replace + c.total.remove
        c.byAddress = byAddress
    end

    -- Which sequences run, and where, as a text to compare.
    local function positions(ctx)
        local out = {}
        for _, h in ipairs(Obj.children(Seq.pool(ctx))) do if Seq.runs(h) then out[#out + 1] = tostring(Obj.no(h)) .. " " .. Seq.position({ h = h }) end end
        return table.concat(out, ",")
    end

    -- A sequence as a Book, from what was read already, so only with the fixtures of this clone.
    --   changed: see onStage, nil for how it is now
    local function bookOf(ctx, boxes, seq, changed)
        local book, parts, flags = Book.open(ctx, seq), {}, {}
        for _, box in ipairs(boxes) do
            if box.kind == "cue" and has(box.numbers, seq.no) then
                local want, rows = changed and changed(box), box.rows
                if want and next(want) ~= nil then
                    rows = {}
                    for ui, v in pairs(box.rows) do rows[ui] = v end
                    for ui, v in pairs(want) do rows[ui] = v or nil end
                end
                parts[box.k], flags[box.k] = parts[box.k] or {}, flags[box.k] or {}
                table.insert(parts[box.k], { no = box.part, rows = rows, readable = not box.unreadable })
                flags[box.k][box.part] = Cue.flag(box.h, "TrackingDistance")
                ctx:work(5)
            end
        end
        for _, page in ipairs(book.pages) do
            if parts[page.k] then page.parts = Book.page(page.k, parts[page.k], flags[page.k]).parts end
        end
        return book
    end

    -- What would change on stage now, as a sentence, or nil.
    --   changed: function(box) that returns { [channel or patch index] = value or false } for what changes in it
    --   known:   whether these are the values that it would have afterwards. Otherwise every change counts
    local function onStage(ctx, boxes, changed, known)
        local cues, presets, groups, channels = {}, {}, {}, {}
        for _, box in ipairs(boxes) do
            local want = changed(box)
            if want and next(want) ~= nil then
                if box.kind == "cue" then
                    for _, no in ipairs(box.numbers) do
                        cues[no] = math.min(cues[no] or box.k, box.k) -- the first cue that changes
                    end
                elseif box.kind == "preset" then
                    presets[box.address] = { key = box.key, want = want }
                    for ui in pairs(want) do channels[ui] = true end
                elseif box.kind == "group" then
                    local mode = Obj.text(box.h, "Mode") or ""
                    if mode ~= "" and lower(mode) ~= "none" then return box.key .. " is a group master (mode " .. mode .. "), and this would change its fixtures" end
                    groups[box.address or ""] = box.key
                end
            end
        end
        local function uses(ui, v)
            for address in pairs(Value.presets(v)) do
                if presets[address] and (presets[address].want[ui] ~= nil or presets[address].want[Value.otherHalf(ui)] ~= nil) then return presets[address].key end
            end
        end
        for _, h in ipairs(Obj.children(Seq.pool(ctx))) do
            local seq = { no = Obj.no(h), h = h, name = Obj.name(h) }
            local playing, current = Seq.playing(ctx, seq, true)
            if playing then
                local head = "Sequence " .. seq.no .. " is running"
                if not current then return head .. ", and its current cue cannot be read" end
                head = head .. " in cue " .. cueText(current)
                local before, first = bookOf(ctx, boxes, seq), cues[seq.no]
                if first then
                    if not known and (first <= current or not Seq.releasesFirst(seq)) then return head .. ", and this would change cue " .. cueText(first) end
                    local n = known and Book.effect(ctx, before, bookOf(ctx, boxes, seq, changed), current) or 0
                    if n > 0 then return head .. ", where this would change " .. n .. (n == 1 and " value" or " values") end
                end
                if next(channels) ~= nil then
                    for ui, e in pairs(Book.look(ctx, before, current, channels)) do
                        local key = e.v and uses(ui, e.v)
                        if key then return head .. ", which uses " .. key .. ", and this would change that preset" end
                    end
                end
                for _, box in ipairs(next(groups) ~= nil and boxes or {}) do
                    if box.kind == "cue" and has(box.numbers, seq.no) and box.k <= current then
                        for address in pairs(box.groups) do
                            if groups[address] and next(changed(box) or {}) == nil then
                                return head .. ", and cue " .. cueText(box.k) .. " has a recipe with " .. groups[address] .. ", which could be cooked again"
                            end
                        end
                    end
                end
            end
            ctx:work(1)
        end
        if next(channels) ~= nil then
            for ui, v in pairs(Prog.scan(ctx).rows) do
                local key = channels[ui] and uses(ui, v)
                if key then return "Fixture " .. tostring(Channel.info(ctx, ui).fixture) .. " has " .. key .. " in a live programmer, and this would change that preset" end
            end
        end
        return nil
    end

    local function wantOf(box) return box.want end

    -- ---- answers ----

    local function pairsOut(ctx, c)
        local out = Json.array({})
        for i, p in ipairs(c.pairs) do out[i] = { from = Fixture.label(Fixture.info(ctx, p.from)), to = Fixture.label(Fixture.info(ctx, p.to)) } end
        return out
    end

    -- The objects where something happens, or where the target keeps something of its own.
    local function boxesOut(c, out)
        local lists, hidden, alone = { cue = Json.array({}), preset = Json.array({}), group = Json.array({}), world = Json.array({}) }, 0, 0
        for _, box in ipairs(c.boxes) do
            local n = box.count
            if n and (n.source > 0 or n.remove > 0) then
                local list = lists[box.kind]
                local row = { object = box.key, name = box.name, along = box.along, estimated = box.guessed }
                for key, v in pairs(n) do if v > 0 then row[key] = v end end
                if #list < LISTED then list[#list + 1] = row else hidden = hidden + 1 end
            end
            if box.planned and (box.forTypes or box.types and next(box.types) ~= nil) then alone = alone + 1 end
        end
        out.cues, out.presets, out.groups, out.worlds = lists.cue, lists.preset, lists.group, #lists.world > 0 and lists.world or nil
        out.not_listed = hidden > 0 and hidden or nil
        out.total = c.total
        out.presets_for_fixture_types = alone > 0 and alone or nil
    end

    -- Where the target has the same value in another part of a cue than the source. Both stay there, and the higher part counts.
    local function inTwoParts(c)
        local cues, out = {}, {}
        for _, box in ipairs(c.boxes) do
            if box.kind == "cue" and box.planned then
                local key = box.numbers[1] .. " " .. box.k
                cues[key] = cues[key] or {}
                table.insert(cues[key], box)
            end
        end
        for _, list in pairs(cues) do
            local hit = false
            for _, box in ipairs(#list > 1 and list or {}) do
                for ui, v in pairs(box.want) do
                    for _, other in ipairs(list) do
                        local stays = other.want[ui]
                        if stays == nil then stays = other.rows[ui] end
                        hit = hit or v and other ~= box and stays and c.from[math.floor(ui)] and not other.rows[c.from[math.floor(ui)] + ui % 1] and true
                    end
                end
            end
            if hit then out[#out + 1] = (list[1].key:gsub(" Part %d+$", "")) end
        end
        table.sort(out)
        return out
    end

    local function warnings(ctx, c)
        if #c.types > 0 then
            ctx:warn("Some targets are of another fixture type or mode than their source, see different_types. MA3 converts the values, so the numbers for them are estimates.")
        end
        for _, t in ipairs(c.types) do
            if #t.target_does_not_have > 0 then
                ctx:warn("Fixture " .. tostring(t.to) .. " (" .. t.to_type .. ") does not have " .. table.concat(t.target_does_not_have, ", ") .. ", which fixture " .. tostring(t.from) .. " has.")
            end
        end
        for _, box in ipairs(c.boxes) do
            if box.planned and box.unreadable then ctx:warn(box.key .. " holds values that the console does not hand out, so they are not in these numbers.") end
        end
        local kept = {}
        for _, box in ipairs(c.boxes) do if box.backup and box.want and next(box.want) ~= nil then kept[#kept + 1] = box.key end end
        if #kept > 0 then
            ctx:warn(some(kept) .. (#kept == 1 and " was" or " were") .. " deleted here and moved to the backups, but recipes or cues still use "
                .. (#kept == 1 and "it" or "them") .. ", so MA3 clones in there too. The undo of that deletion needs override=True then.")
        end
        local double = inTwoParts(c)
        if #double > 0 then
            ctx:warn("In " .. some(double)
                .. " the target has some of these values in another part than the source. They stay there as well, and the highest part counts.")
        end
        if c.alone then
            ctx:warn("Without dependencies the presets are not touched. Where the target is not in a preset of the source, it gets plain values "
                .. "that do not follow the preset.")
        end
    end

    -- ---- afterwards ----

    -- Fingerprints of an object: of everything in it, and of the targets only. Oops brings the whole object back, so its name,
    -- times and so on are in the first one.
    local function prints(ctx, c, box)
        local all, mine = Hash.new(), Hash.new()
        local function add(key, text, target)
            Hash.add(all, key .. " " .. text .. "\n")
            if target then Hash.add(mine, key .. " " .. text .. "\n") end
        end
        if box.kind == "cue" then add("cue", Cue.propsPrint(Cue.props(box.cue)) .. " " .. tostring(Obj.text(box.cue, "Note")))
        else for _, name in ipairs({ "Name", "Note", "Appearance" }) do add(name, tostring(Obj.text(box.h, name))) end end
        ctx:work(20)
        if box.set then
            local targets = {}
            for _, p in ipairs(c.pairs) do targets[p.to] = true end
            for _, sf in ipairs(sortedKeys(box.set)) do add(sf, "", targets[sf]) end
        else
            local full = { kind = box.kind, h = box.h }
            readRows(ctx, full)
            for _, ui in ipairs(sortedKeys(full.types)) do add(ui, "type", c.from[ui] ~= nil) end
            for _, ui in ipairs(sortedKeys(full.rows)) do
                local v = full.rows[ui]
                if not Cue.workedOut(ctx, ui, v) then add(ui, Value.canon(v), c.from[math.floor(ui)] ~= nil) end
            end
        end
        return Hash.text(all), Hash.text(mine)
    end

    -- Compares what is there now with the plan. Returns the boxes that changed, and what is not as planned.
    local function compare(ctx, c, now)
        local changed, wrong, more, recooked = {}, {}, {}, 0
        local byKey = {}
        for _, box in ipairs(now) do byKey[box.key] = box end
        for _, old in ipairs(c.boxes) do
            local new, n, bad = byKey[old.key], 0, 0
            if new and old.set then
                for _, p in ipairs(c.pairs) do
                    local want = old.want and old.want[p.to]
                    if want == nil then want = old.set[p.to] or false end
                    local is = new.set[p.to] or false
                    if is ~= (old.set[p.to] or false) then n = n + 1 end
                    if is ~= want then bad = bad + 1 end
                end
                ctx:work(#c.pairs)
            elseif new then
                local seen = {}
                for _, rows in ipairs({ old.rows, new.rows, old.want or {} }) do for ui in pairs(rows) do if c.from[math.floor(ui)] ~= nil then seen[ui] = true end end end
                for ui in pairs(seen) do
                    local was, is, want = old.rows[ui], new.rows[ui], old.want and old.want[ui]
                    if want == nil then want = was end
                    local channel = math.floor(ui)
                    local source = c.from[channel] and new.rows[c.from[channel] + ui % 1]
                    local function same(a, b) return (not a and not b) or (a and b and Value.stored(a, b) and Value.stored(b, a)) or false end
                    local fine = same(is, want) or c.guess[channel] or (c.alone and is and want and Value.same(is, want))
                    if not same(was, is) then
                        n = n + 1
                        -- What the source has got in the meantime as well is right.
                        if not fine and same(is, source) then fine = true end
                    end
                    if not fine and (is and is.cooked or want and want.cooked) then recooked, fine = recooked + 1, true end
                    if not fine then bad = bad + 1 end
                end
                ctx:work(countKeys(seen))
            end
            if new and new.types and old.types then
                for ui in pairs(new.types) do if c.from[ui] ~= nil and not old.types[ui] then n = n + 1 end end
                for ui in pairs(old.types) do if c.from[ui] ~= nil and not new.types[ui] then n = n + 1 end end
            end
            if not new and old.want and next(old.want) ~= nil then bad = 1 end
            if n > 0 then
                changed[#changed + 1] = new
                if not old.planned then more[#more + 1] = new.key end
            end
            if bad > 0 and old.planned then wrong[#wrong + 1] = old.key .. ": " .. bad .. (bad == 1 and " value is" or " values are") .. " not as expected" end
        end
        return changed, wrong, more, recooked
    end

    -- ---- the way back ----

    -- What Oops would take back at this station: the names of the steps, the newest one last.
    local function undoSteps()
        local ok, list = pcall(function()
            for _, h in ipairs(CmdObj():Children()) do if Obj.name(h) == "Undos" then return h:Children() end end
        end)
        return ok and type(list) == "table" and list or {}
    end

    local function newestStep()
        local list = undoSteps()
        return #list > 0 and Obj.name(list[#list]) or nil
    end

    local function wayBack(change)
        return change.saved and "The way back is the show file: \"" .. tostring(change.saved.show) .. "\" was saved at " .. tostring(change.saved.at)
            .. ", right before the clone. If it was saved again after that, MA3 has the older file in its backups. "
            .. "Loading it loses everything that was done since, so only the operator can decide that."
            or "The show was not saved before this clone (save_show=False), so I know of no other way back."
    end

    --   change: the undo that this undoes, or nil
    local function run(ctx, a, change)
        if not a.dry_run then
            Setup.require(ctx, "cloning")
            Preview.needClean()
        end
        ctx.step = "looking up the fixtures"
        local c = pair(ctx, a)
        c.scope = scopeOf(ctx, a.scope)
        local wanted = {}
        for ui, from in pairs(c.from) do wanted[ui] = true if from then wanted[from] = true end end
        ctx.step = "reading groups, presets and cues"
        c.boxes = readAll(ctx, wanted)
        planAll(ctx, c)
        local text = "from " .. trim(a.source) .. " to " .. trim(a.target) .. (trim(a.scope or "") ~= "" and " in " .. trim(a.scope) or "")
        local out = { mode = c.mode, scope = trim(a.scope or "") ~= "" and scopeText(c.scope) or "all groups, worlds, presets and sequences of this data pool" }
        out.pairs = pairsOut(ctx, c)
        out.different_types = #c.types > 0 and c.types or nil
        boxesOut(c, out)
        warnings(ctx, c)
        local losses = c.total.replace + c.total.remove
        local loss = losses > 0 and "This would replace " .. c.total.replace .. " and remove " .. c.total.remove .. " values or places in groups that the target has already. "
            .. "MergeLowPriority keeps them, override=True goes on anyway." or nil
        ctx.step = "looking at the stage"
        local effect = c.changes > 0 and onStage(ctx, c.boxes, wantOf, true) or nil
        if a.dry_run then
            out.dry_run, out.would_stop = true, not a.override and loss or nil
            out.stage = effect
            out.needs_setup = not Setup.allowed() or nil
            return out
        end
        if c.changes == 0 then
            out.changed, out.message = false, "There is nothing to do: the source has no values here that the target does not have already, or keeps."
            return out
        end
        if loss and not a.override then fail("would_overwrite", loss .. " Nothing was changed. dry_run=True shows where.") end
        Stage.permit(ctx, effect, a.allow_live)
        for _, box in ipairs(c.boxes) do
            if box.want and next(box.want) ~= nil and (Obj.locked(box.h) or box.cue and (Obj.locked(box.cue) or Obj.locked(box.seq.h))) then
                fail("object_locked", box.key .. " is locked at the console. Nothing was changed.")
            end
        end

        -- One command for so many fixtures as fit into it. MA3 starts again with the first source by itself.
        local step = #c.source == #c.target and MANY or MANY // #c.source * #c.source
        if step == 0 then fail("bad_argument", "At most " .. MANY .. " sources are possible when there are more targets than sources.") end
        -- The trap: next to anything else in the scope, "Sequence 1 Cue 2" means all cues of sequence 1. So
        -- each term with cues gets a command of its own.
        local commands, rest, scopes = {}, {}, {}
        for _, t in ipairs(c.scope) do
            if t.first then scopes[#scopes + 1] = { t } else rest[#rest + 1] = t end
        end
        if #rest > 0 then table.insert(scopes, 1, rest) end
        for first = 1, #c.target, step do
            local from, to, seen = {}, {}, {}
            for i = first, math.min(first + step - 1, #c.target) do
                local p = c.pairs[i]
                if not seen[p.from] then from[#from + 1], seen[p.from] = Fixture.info(ctx, p.from).fid, true end
                to[#to + 1] = Fixture.info(ctx, p.to).fid
            end
            for _, scope in ipairs(scopes) do
                commands[#commands + 1] = "Clone Fixture " .. table.concat(from, " + ") .. " At Fixture " .. table.concat(to, " + ") .. " If " .. scopeText(scope)
                    .. " /" .. c.mode .. (c.alone and " /NoDependencies" or "") .. " /NoConfirmation"
                if #commands[#commands] > MAX_COMMAND_LENGTH then fail("bad_argument", "This makes a command that is too long for the console. Use a smaller scope or fewer fixtures.") end
            end
        end

        local before = {} -- fingerprints of the targets in what will change
        for _, box in ipairs(c.boxes) do
            if box.want and next(box.want) ~= nil then
                local _, mine = prints(ctx, c, box)
                before[box.key] = mine
            end
        end
        local saved
        if a.save_show ~= false then
            ctx.step = "saving the show"
            Thing.saveShow(ctx)
            local ok, need = pcall(NeedShowSave)
            if ok and need ~= false then
                fail("not_saved", "MA3 said OK, but it does not say that the show is saved, so nothing was cloned. Save it at the console and use save_show=False.")
            end
            saved = { show = Station.network("ShowFile"), at = os.date("%Y-%m-%d %H:%M:%S") }
        end

        local entry = { kind = "clone", summary = (change and "Redid: " or "") .. "Cloned " .. text .. " (" .. c.mode .. ")", saved = saved,
            items = Json.array({}), undo_of = change and change.id,
            args = { source = a.source, target = a.target, scope = a.scope, mode = a.mode, no_dependencies = a.no_dependencies, save_show = a.save_show } }
        entry.step = "MCP: Clone " .. tostring(ctx.id)
        ctx:openUndo(entry.step)
        ctx.step = "cloning"
        local changed, wrong, more, recooked
        local _, id = Thing.change(ctx, entry, function()
            local ok, err = pcall(function()
                for try = 1, 5 do
                    local at = positions(ctx)
                    if not a.allow_live then Stage.stopIfLive(onStage(ctx, c.boxes, wantOf, true)) end
                    if ctx:hold(function()
                        if not a.allow_live and positions(ctx) ~= at then return false end
                        for _, command in ipairs(commands) do ctx:cmd(command, true) end
                        return true
                    end) then return end
                    if try == 5 then
                        fail("changed", "The sequences went on every time I looked whether this would change the stage, so nothing was cloned. "
                            .. "Try again when they stay in a cue.", { retry_safe = true })
                    end
                end
            end)
            if not ctx.touched then error(err, 0) end
            ctx.step, ctx.cleaning = "reading everything again", true
            for _ = 1, 2 do
                ctx:pause(0.3)
                changed, wrong, more, recooked = compare(ctx, c, readAll(ctx, wanted))
                if #wrong == 0 then break end
            end
            for i, box in ipairs(changed) do
                local all = prints(ctx, c, box)
                entry.items[i] = { key = box.key, kind = box.kind, sequence = box.seq and box.seq.no, k = box.k, before = before[box.key], after = all }
            end
            if not ok then error(err, 0) end
            if #changed == 0 then fail("not_applied", "MA3 said OK, but nothing was cloned.") end
        end)
        out.changed, out.change_id, out.changed_objects, out.saved = true, id, #changed, saved
        if #wrong > 0 then
            out.differences = Json.array({})
            for i = 1, math.min(#wrong, 20) do out.differences[i] = wrong[i] end
            ctx:warn("In " .. #wrong .. (#wrong == 1 and " object" or " objects") .. " MA3 did something else than the numbers here say, see differences. Look at them.")
        end
        if #more > 0 then
            out.also_changed = Json.array({})
            for i = 1, math.min(#more, 20) do out.also_changed[i] = more[i] end
            ctx:warn("MA3 also changed the target in " .. #more .. (#more == 1 and " object" or " objects") .. " outside of the scope, see also_changed.")
        end
        if recooked > 0 then ctx:warn(recooked .. " values of recipes are different from those of the source, because MA3 cooked them again for the larger groups.") end
        out.undo = "ma3_undo_change takes this back as long as nothing else was done at the station of the agent. After that: " .. wayBack(entry)
        return out
    end

    -- One Oops takes back a clone completely. So this works as long as the clone is the newest step of this station, and
    -- nobody at another one has changed the same objects: Oops would take that back as well.
    Thing.undo.clone = function(ctx, change, a)
        if change.undid then -- undoing an undo means cloning again, with all the checks
            local args = { dry_run = a.dry_run, allow_live = a.allow_live }
            for key, v in pairs(change.args) do args[key] = v end
            args.override = a.override -- what was fine to lose then is not what would be lost now
            local out = run(ctx, args, change)
            out.undone, out.summary = out.change_id and change.id, change.summary
            return out
        end
        if not a.dry_run then Setup.require(ctx, "the undo of a clone") end
        local summary = tostring(change.summary)
        if newestStep() ~= change.step then
            fail("cannot_undo", "Something else was done at this station after the clone, and Oops would take that back first. Nothing was undone. " .. wayBack(change))
        end
        local c = pair(ctx, change.args)
        local wanted = {}
        for ui in pairs(c.from) do wanted[ui] = true end
        local boxes, byKey, newer, touched = readAll(ctx, wanted), {}, {}, {}
        for _, box in ipairs(boxes) do byKey[box.key] = box end
        for _, item in ipairs(change.items or {}) do
            local box = byKey[item.key]
            if not box then newer[#newer + 1] = item.key
            else
                local all = prints(ctx, c, box)
                if all ~= item.after then newer[#newer + 1] = item.key end
                touched[box.key] = {}
                for ui in pairs(box.rows or {}) do if c.from[math.floor(ui)] ~= nil then touched[box.key][ui] = true end end
                if next(touched[box.key]) == nil then touched[box.key][-1] = true end
            end
        end
        local problem = change.state ~= "done" and "This clone ended with an error, so I do not know everything that it changed, "
            .. "or whether somebody changed the same since then. Nothing was undone. Use override=True to undo it anyway." or #newer > 0 and "Somebody changed the same objects since the clone: " .. some(newer)
            .. ". Oops would take that back as well, so nothing was undone. To lose the newer values, use override=True." or nil
        local effect = onStage(ctx, boxes, function(box) return touched[box.key] end, false)
        local does = "one Oops takes the clone out of " .. #(change.items or {}) .. " objects"
        if a.dry_run then
            return { dry_run = true, summary = summary, does = Json.array({ does }), would_stop = not a.override and problem or nil, stage = effect }
        end
        if problem and not a.override then fail("changed", problem) end
        Stage.permit(ctx, effect, a.allow_live)
        local entry = { kind = "clone", summary = undoneText(summary), undo_of = change.id, undid = true, args = change.args, saved = change.saved }
        local left = {}
        Log.begin(ctx, entry)
        local ok, err = pcall(function()
            ctx:hold(function()
                if newestStep() ~= change.step then fail("changed", "Something else was done at this station just now, so nothing was undone. " .. wayBack(change)) end
                ctx:cmd("Oops /NoConfirmation", true)
            end)
            ctx.cleaning = true
            if not ctx:waitFor(2, function() return newestStep() ~= change.step end) then
                fail("not_applied", "MA3 said OK, but the clone is still there. " .. wayBack(change))
            end
            ctx:pause(0.3)
            for _, item in ipairs(change.items or {}) do
                local box = byKey[item.key]
                if box and Obj.alive(box.h) then
                    if box.set then
                        box.set = {}
                        for _, m in ipairs(members(box.h)) do box.set[m.sf] = true end
                    end
                    local _, mine = prints(ctx, c, box)
                    if item.before and mine ~= item.before then left[#left + 1] = item.key end
                end
            end
            if #left > 0 and #left == #(change.items or {}) then fail("not_applied", "MA3 said OK, but the clone is still there. " .. wayBack(change)) end
        end)
        ctx.cleaning = true
        Log.close(ctx, entry, ok, err)
        if #left > 0 then
            ctx:warn("The targets are not exactly as they were before the clone in " .. some(left) .. ". " .. wayBack(change))
        end
        return { undone = change.id, summary = summary, does = Json.array({ does }), change_id = entry.id }
    end

    operation("clone.run", "program", "cloning", function(ctx, a)
        ctx.summary = "Clone " .. tostring(a.source) .. " to " .. tostring(a.target)
        return run(ctx, a)
    end)
end
cloning()
end
-- end clone


-- =============================================================================
-- RUNNING REQUESTS
-- =============================================================================

-- Characters of an answer that are kept for a client that asks later.
local KEEP = { off = 2048, read = 2048, program = 65536, full = 65536 }

local function errorTable(e)
    if type(e) == "table" then return e end
    return { code = "plugin_error", message = "The plugin ran into an error: " .. tostring(e) }
end

local function execute(req)
    -- Never run a request twice, whatever the network share does. Only the last one is answered
    -- again: an old copy must not hide the answer to a newer request.
    local known = Ledger.find(req.id)
    if known or Ledger.isOld(req.id) then
        if known and known.reply and req.id == G.lastRequest then Ipc.answer(req.id, "done", known.reply) end
        return
    end
    local function refuse(code, message)
        Ipc.answer(req.id, "done", { ok = false, error = { code = code, message = message, ran = "no" } })
    end
    local op = Ops[req.op]
    if not op then
        return refuse("unknown_op", "The plugin on the console (version " .. VERSION .. ") does not know \"" .. tostring(req.op) .. "\". Install the plugin that belongs to this MCP server.")
    end
    -- A request that was written for an earlier start of the plugin or another show must not run now.
    if req.op ~= "hello" and req.inst ~= Station.visit() then
        return refuse("plugin_restarted", "The plugin was restarted or another show was loaded since the last request. Nothing was run.")
    end

    local ctx = Ctx.new(req)
    ctx.args = type(req.args) == "table" and req.args or {}
    local changing = Mode.LEVEL[op.level] >= Mode.LEVEL.program and not ctx.args.dry_run
    local entry = Ledger.begin(req.id, req.op, changing)
    entry.dry_run = ctx.args.dry_run and true or nil
    G.requests, G.lastRequest = (G.requests or 0) + 1, req.id
    Ipc.answer(req.id, "run", { op = req.op })
    local ok, result = pcall(function()
        local anytime = op.anytime and op.anytime(ctx.args)
        if not anytime then Mode.require(op.level, op.what) end
        local problem = Station.problem()
        if problem and Mode.LEVEL[op.level] >= Mode.LEVEL.program then fail("wrong_user", problem) end
        if problem then ctx:warn(problem) end
        ctx.level = anytime and "off" or op.level
        return op.run(ctx, ctx.args)
    end)
    ctx.cleaning, ctx.guard = true, nil
    ctx:closeUndo()

    local reply = { ok = ok, mode = Mode.get() }
    if #ctx.warnings > 0 then reply.warnings = ctx.warnings end
    if ok then
        reply.result = result
    else
        reply.error = errorTable(result)
        reply.error.ran = ctx.touched and "yes" or "no"
    end
    -- What a client can still ask for after a timeout. Reading can simply be repeated.
    local text = Json.encode(reply)
    entry.state, entry.finished = "done", os.time()
    entry.reply = Json.raw(#text <= KEEP[op.level] and text or Json.encode({ ok = ok, error = reply.error, too_long = true }))
    -- The operator sees what is changed, not everything that is read.
    if not ok and (changing or reply.error.code == "plugin_error") then
        log(ctx.clientName .. ": " .. (ctx.summary or op.what) .. " failed: " .. tostring(reply.error.message))
    elseif ok and changing and not ctx.logged then
        log(ctx.clientName .. ": " .. (ctx.summary or op.what))
    end
    Ipc.answer(req.id, "done", Json.raw(text), function() ctx:pause() end)
end


-- =============================================================================
-- START AND STOP
-- =============================================================================

local function isRunningNow()
    return G.loop ~= nil and os.time() - (G.beat or 0) < 10
end

local function modeLine()
    local mode = Mode.get()
    local text = {
        off = "agents are switched off",
        read = "agents may only read",
        program = "agents may read and program; playback and raw commands are locked",
        full = "agents may do everything, also run playback",
    }
    return "mode " .. mode .. ": " .. text[mode]
end

-- Four macros for the modes, so that every station has a stop button.
local function storeMacros(first)
    local macros = {
        { "MCP stop", "off" }, { "MCP read only", "read" }, { "MCP program", "program" }, { "MCP full access", "full" },
    }
    for i = 0, #macros - 1 do
        if Obj.at("Macro " .. (first + i)) then
            return log("macro " .. (first + i) .. " exists already. Nothing was stored. Choose a number with four free macros.")
        end
    end
    local ok, err = pcall(function()
        for i, m in ipairs(macros) do
            local address = "Macro " .. (first + i - 1)
            local command = 'SetGlobalVariable "MCP_MODE" "' .. m[2] .. '"'
            Cmd("Store " .. address .. " /NoConfirmation")
            Cmd("Label " .. address .. ' "' .. m[1] .. '"')
            Cmd("Store " .. address .. ".1 /NoConfirmation")
            local line = Obj.at(address .. ".1")
            if not line then error("the line of " .. address .. " was not created", 0) end
            line:Set("Command", command)
            if Obj.text(line, "Command") ~= command then error(address .. " holds " .. tostring(Obj.text(line, "Command")), 0) end
        end
    end)
    if ok then log("stored macros " .. first .. " to " .. (first + #macros - 1) .. ". They work on every station in the session.")
    else log("the macros could not be stored: " .. tostring(err)) end
end

local function start(override)
    if not Files.use(Files.directory(override)) then
        log("cannot write to " .. Files.dir .. ". Not started. Set another folder with  Plugin \"MCP Server\" \"dir=<folder>\"")
        return
    end
    -- From here on this call counts as running, so that a second one does not start a second loop.
    local mine = {}
    G.loop, G.beat, G.stop = mine, os.time(), false
    local who = Station.other()
    if G.loop ~= mine then return end
    if who then
        G.loop = nil
        log("not started, because the plugin is already running on " .. who .. ". Agents can only work on one station. "
            .. "Stop it there first if they should work on this one.")
        return
    end
    if not Ipc.start() then
        G.loop = nil
        log("cannot write " .. Files.response .. ". Not started.")
        return
    end
    -- The plugin only runs while somebody programs, so starting it is the permission for everything. Agents cannot
    -- start it, and the operator can lower the mode at any time.
    if Mode.stored() ~= "full" then Mode.set("full") end
    Setup.unlock()

    local user = Station.user()
    if user ~= G.user then G.lease, G.ours = nil, nil end -- those were about another programmer
    G.user = user
    -- Random numbers alone can be the same on two stations that start in the same second.
    local origin = table.concat({ Station.network("HostName") or "?", user or "?", tostring(mine), clock(), math.random() }, " ")
    G.instance = string.format("%s-%08x", os.date("%y%m%d%H%M%S"), Hash.crc32(origin))
    G.startedText = os.date("%Y-%m-%d %H:%M:%S")
    G.requests = 0
    Ledger.restart()
    Station.sign(true)

    log("version " .. VERSION .. " started, folder " .. Files.dir)
    log("agents work as user " .. (user or "?") .. " at this station")
    log(modeLine())
    if Preview.journal() then
        log("an edit was interrupted and may have left values in the Preview programmer. An agent can clean up with ma3_recover.")
    end
    while G.loop == mine and not G.stop do
        local gap = os.time() - G.beat
        G.beat = os.time()
        local ok, err = pcall(function()
            local other = Station.sign()
            if other then
                log("the plugin was started on " .. other .. ", so it stops here")
                G.stop = true
                return
            end
            local req = Ipc.next()
            if req and gap > LATE_SECONDS then
                -- Whoever asked has given up long ago, and the show may be somewhere else now.
                Ipc.answer(req.id, "done", { ok = false, error = { code = "late", ran = "no", retry_safe = true,
                    message = "The console stood still for " .. gap .. " seconds, so this request came too late. Nothing was run. If it still makes sense, repeat it." } })
                log("ignored a request that waited while the console stood still (" .. gap .. " seconds)")
            elseif req then
                execute(req)
            end
        end)
        if not ok then log("error: " .. errorTable(err).message) end
        coroutine.yield(POLL_SECONDS)
    end
    if G.loop == mine then
        Ipc.flush()
        Station.leave()
        G.loop, G.stop = nil, false
        log("stopped")
    end
end

local function printStatus()
    if isRunningNow() then
        log("version " .. VERSION .. " is running since " .. tostring(G.startedText) .. ", folder " .. tostring(Files.dir or Files.directory())
            .. ", " .. tostring(G.requests or 0) .. " requests, user " .. tostring(G.user))
        if Station.problem() then log(Station.problem()) end
    else
        log("not running on this station. If agents should work here, start it with  Plugin \"MCP Server\"")
    end
    log(modeLine())
    if G.lastChange then log("last change: " .. G.lastChange) end
    if G.needsRecovery then log("needs ma3_recover: " .. G.needsRecovery) end
end

local function Main(_, argument)
    local text = trim(argument or "")
    local key, value = text:match("^([A-Za-z]+) *= *(.-)$")
    local word = lower(key or text)
    local running = isRunningNow()

    if word == "stop" then
        if running then G.stop = true log("stopping") else log("not running") end
    elseif word == "status" then
        printStatus()
    elseif word == "macros" and tonumber(value) then
        storeMacros(math.floor(tonumber(value)))
    elseif word == "mode" and Mode.LEVEL[lower(value or "")] then
        -- Does not start the plugin: this may be the station of the operator.
        Mode.set(lower(value))
        log(modeLine())
        if not running then log("the plugin is not running on this station") end
    elseif word == "dir" and value ~= "" then
        if running then
            log("already running. Stop it first with  Plugin \"MCP Server\" \"stop\"")
        else
            pcall(function() SetVar(UserVars(), "MCP_IPC_DIR", value) end)
            return start(value)
        end
    elseif word == "" or word == "start" then
        if running then
            log("already running, " .. modeLine())
        else
            return start()
        end
    else
        log("unknown argument \"" .. text .. "\". Use stop, status, mode=read|program|full|off, macros=<number> or dir=<folder>.")
    end
    -- onPC calls Cleanup when any call of the plugin ends. This call ends while the loop of
    -- another one goes on, so its Cleanup must leave that loop alone.
    if running then G.skipCleanup = (G.skipCleanup or 0) + 1 end
end

local function Cleanup()
    if (G.skipCleanup or 0) > 0 then
        G.skipCleanup = G.skipCleanup - 1
        return
    end
    -- The console ended the loop itself, for example because the plugins were reloaded.
    if G.undo and Obj.alive(G.undo) then pcall(function() CloseUndo(G.undo) end) end
    if G.loop then pcall(Station.leave) end
    G.loop, G.undo = nil, nil
end

return Main, Cleanup
