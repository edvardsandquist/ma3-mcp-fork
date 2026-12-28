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

  Plugin "MCP Server"                  start (agents may read and program)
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

Runs with Lua 5.4 and 5.5, written for grandMA3 2.5.
Original plugin: https://github.com/Pahegi/ma3-mcp
SPDX-License-Identifier: AGPL-3.0-or-later
================================================================================
--]]

local VERSION = "3.0.0"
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

    function Ctx:openUndo(label)
        if self.undo then return end
        local ok, h = pcall(function() return CreateUndo(label) end)
        if ok then self.undo, G.undo = h, h end
    end

    function Ctx:closeUndo()
        if not self.undo then return end
        pcall(function() CloseUndo(self.undo) end)
        self.undo, G.undo = nil, nil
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

    -- A property as the console shows it, for example "3.00".
    function Obj.text(h, name)
        local ok, v = pcall(function() return h:Get(name, Enums.Roles.Edit) end)
        if not ok or v == nil then v = Obj.get(h, name) end
        if v == nil then return nil end
        if Obj.is(v) then return Obj.name(v) end
        return trim(v)
    end

    -- Frames per second, when the user profile shows parts of a second as frames.
    local function frameRate()
        local ok, profile = pcall(CurrentProfile)
        local text = ok and Obj.is(profile) and Obj.text(profile, "FrameReadout") or ""
        local fps = tonumber(text:match("%d+"))
        return fps and fps > 0 and fps or nil
    end

    -- Seconds from a time as the console writes it, or nil when it is none ("None", "CueTiming").
    -- How it looks is a setting of the user profile: 90 seconds are "1m30.00" or "1:30.00", a day
    -- and more "1d2h3m4" or "1.02:03:04", and half a second more is ":12" at 25 frames per second.
    function Obj.seconds(text)
        local s = lower(trim(text))
        if s:match("^%d+%.?%d*$") then return tonumber(s) end
        local total = 0
        local fps = s:find(":", 1, true) and frameRate()
        if fps then
            local before, frames = s:match("^(.*):(%d+)$")
            if before then s, total = before, tonumber(frames) / fps end
        end
        local days, rest = s:match("^(%d+)%.(%d+:%d+:.*)$")
        if days then s, total = rest, total + tonumber(days) * 86400 end
        local units
        for _, unit in ipairs({ { "d", 86400 }, { "h", 3600 }, { "m", 60 } }) do
            local n, after = s:match("^(%d+)" .. unit[1] .. "(.*)$")
            if n then s, total, units = after, total + tonumber(n) * unit[2], true end
        end
        if s == "" then return units and total or nil end
        local parts = {}
        for part in (s:gsub("s$", "") .. ":"):gmatch("([^:]*):") do
            if not part:match("^%d+%.?%d*$") then return nil end
            parts[#parts + 1] = tonumber(part)
        end
        if #parts > 3 then return nil end
        for i, n in ipairs(parts) do total = total + n * 60 ^ (#parts - i) end
        return total
    end

    -- A time property in seconds, or its text when it is no time.
    function Obj.time(h, name)
        local s = Obj.text(h, name)
        if s == nil or s == "" then return nil end
        return Obj.seconds(s) or s
    end

    -- Whether two times are the same as far as the console shows them.
    function Obj.sameTime(a, b)
        if type(a) ~= "number" or type(b) ~= "number" then return a == b end
        local fps = frameRate()
        return math.abs(a - b) <= (fps and 1 / fps or 0.02)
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

    -- Never pass a range of pages or executors: that hangs onPC 2.5.1 for good.
    function Obj.list(address)
        local ok, t = pcall(function() return ObjectList(address) end)
        return ok and type(t) == "table" and t or {}
    end

    -- One object by its address as typed on the command line. Thru has short forms ("T"), so
    -- outside of quotes only plain words, numbers and dots get through.
    local RANGE = { t = true, th = true, thr = true, thru = true }
    function Obj.one(address)
        if type(address) ~= "string" or trim(address) == "" then fail("bad_argument", "An object address is needed, for example \"Sequence 1\".") end
        local bare = address:gsub('"[^"]*"', " "):gsub("'[^']*'", " ")
        local range = address:find("[;*" .. CONTROL .. "]") or bare:find("[^A-Za-z0-9 ._]")
        for word in bare:gmatch("[A-Za-z]+") do range = range or RANGE[lower(word)] end
        if range then
            fail("bad_argument", "Give the address of one object, without Thru, + or *, and put names in quotes, for example Sequence \"Main Show\". A range can hang the console.")
        end
        local ok, h = pcall(function() return GetObject(address) end)
        if ok and h then return h end
        h = Obj.list(address)[1]
        if h then return h end
        fail("not_found", "There is no object at \"" .. address .. "\".")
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
    -- What a (sub)fixture is: { fid = 201, cell = 3, name = "..." }
    function Fixture.info(ctx, sf)
        ctx.fixtures = ctx.fixtures or {}
        local f = ctx.fixtures[sf]
        if f then return f end
        f = { sf = sf }
        ctx.fixtures[sf] = f
        local ok, h = pcall(function() return GetSubfixture(sf) end)
        if not ok or not h then return f end
        f.name = Obj.name(h)
        f.fid = tonumber(Obj.field(h, "fid"))
        f.patch = Obj.field(h, "patch")
        if f.patch ~= nil then f.patch = trim(f.patch) if f.patch == "" then f.patch = nil end end
        f.cid = tonumber(Obj.field(h, "cid"))
        -- The fixtures above it. A cell belongs to one, and a fixture can be inside a grouping
        -- fixture and still have an ID of its own.
        f.above = {}
        local p, cell = h, tostring(Obj.no(h) or "?")
        for _ = 1, 8 do
            p = Obj.parent(p)
            if not p then break end
            local fid = tonumber(Obj.field(p, "fid"))
            if fid then
                f.above[#f.above + 1] = fid
            elseif #f.above == 0 then
                cell = tostring(Obj.no(p) or "?") .. "." .. cell
            end
        end
        if not f.fid and f.above[1] then
            f.parentFid = f.above[1]
            f.cell = cell:find(".", 1, true) and cell or tonumber(cell) or cell
        end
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

    -- Patch index of a fixture ID.
    function Fixture.find(ctx, fid)
        for i = 0, Fixture.count() - 1 do
            local ok, h = pcall(function() return GetSubfixture(i) end)
            if ok and h and tonumber(Obj.field(h, "fid")) == fid then return i, h end
            ctx:work(1)
        end
        fail("not_found", "There is no fixture " .. tostring(fid) .. " in the patch.")
    end

    -- Patch indices of fixtures and everything below them: their cells, and the fixtures inside
    -- a grouping fixture. A selected fixture is listed alone, while its values sit down there.
    function Fixture.family(ctx, set)
        if not ctx.below then
            local below = {}
            for i = 0, Fixture.count() - 1 do
                for _, fid in ipairs(Fixture.info(ctx, i).above or {}) do
                    below[fid] = below[fid] or {}
                    table.insert(below[fid], i)
                end
                ctx:work(2)
            end
            ctx.below = below
        end
        local out = {}
        for sf in pairs(set) do
            out[sf] = true
            local fid = Fixture.info(ctx, sf).fid
            for _, member in ipairs(fid and ctx.below[fid] or {}) do out[member] = true end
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

    -- { ui, sf, fixture, attribute } for a channel index.
    function Channel.info(ctx, ui)
        local c = ctx.channels[ui]
        if c then return c end
        c = { ui = ui }
        ctx.channels[ui] = c
        local ok, u = pcall(function() return GetUIChannel(ui) end)
        c.sf = ok and type(u) == "table" and tonumber(u.sf_index) or map(ctx)[ui]
        if c.sf then
            local f = Fixture.info(ctx, c.sf)
            c.fixture, c.name = Fixture.label(f), f.name
        end
        local okA, a = pcall(function() return GetAttributeByUIChannel(ui) end)
        c.attribute = okA and a and Obj.name(a) or ("Channel " .. ui)
        return c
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

-- One channel as it is in the programmer, in a cue or in a preset:
--   { steps = { { abs = 50, rel = nil }, ... }, link = "Preset address", active = true, ... }
-- The absolute and the relative part can come from different presets: absLink and relLink; link
-- is the first of them. A phaser made of several presets has one in each step instead.
local Value = {}
do
    local STEP = { "absolute", "relative", "accel", "decel", "trans", "width" }
    local SHAPE = { "accel", "decel", "trans", "width" }
    local WHOLE = { "fade", "delay", "speed", "phase", "measure" }

    local function num(v)
        if v == nil then return nil end
        return tonumber(v)
    end

    function Value.read(d)
        local v = { steps = {} }
        for i = 1, 256 do
            local s = d[i]
            if type(s) ~= "table" then break end
            local step = { abs = num(s.absolute), rel = num(s.relative) }
            for _, k in ipairs(STEP) do step[k] = num(s[k]) end
            if Obj.is(s.integrated) then step.integrated, step.preset = Obj.addr(s.integrated), s.integrated end
            v.steps[i] = step
        end
        if #v.steps == 0 and (d.absolute ~= nil or d.relative ~= nil) then
            v.steps[1] = { abs = num(d.absolute), rel = num(d.relative), absolute = num(d.absolute), relative = num(d.relative) }
        end
        for _, k in ipairs(WHOLE) do v[k] = num(d[k]) end
        local absolute = Obj.is(d.abs_preset) and d.abs_preset or (#v.steps == 1 and v.steps[1].preset) or nil
        local relative = Obj.is(d.rel_preset) and d.rel_preset or nil
        v.absLink, v.relLink = absolute and Obj.addr(absolute), relative and Obj.addr(relative)
        v.link, v.linkHandle, v.relHandle = v.absLink or v.relLink, absolute or relative, relative
        v.cooked = num(d.mask_cooked) ~= nil and num(d.mask_cooked) ~= 0
        -- Whether a store would take this programmer value. After a store the first mask is 0. The
        -- second one has a bit for each part of a phaser; bit 64 is on for every value (its place
        -- in the grid), so that bit alone says nothing. Neither does mask_individual.
        local value, phaser = num(d.mask_active_value), num(d.mask_active_phaser)
        v.active = (value == nil and phaser == nil) or (value or 0) ~= 0 or (math.floor(phaser or 0) & ~64) ~= 0
        return v
    end

    function Value.empty(v) return #v.steps == 0 end

    -- The same value without the link to a preset. In the programmer a value keeps showing the
    -- preset that was applied last, also after somebody changed it by hand. A store drops that.
    function Value.unlinked(v)
        local copy = {}
        for k, x in pairs(v) do copy[k] = x end
        copy.link, copy.linkHandle, copy.absLink, copy.relLink, copy.relHandle = nil, nil, nil, nil, nil
        copy.steps = {}
        for i, s in ipairs(v.steps) do
            copy.steps[i] = {}
            for k, x in pairs(s) do copy.steps[i][k] = x end
            copy.steps[i].integrated, copy.steps[i].preset = nil, nil
        end
        return copy
    end

    -- Whether the value follows this preset, with its absolute or its relative part.
    function Value.follows(v, address) return v.absLink == address or v.relLink == address end

    -- Every preset the value comes from: { [address] = handle }
    function Value.presets(v)
        local out = {}
        if v.link then out[v.link] = v.linkHandle end
        if v.relLink then out[v.relLink] = v.relHandle end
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
        local out, last = {}, nil
        for i, s in ipairs(v.steps) do
            if not v.absLink then
                local content = s.integrated or f(s.absolute)
                if not v.relLink then
                    out[#out + 1] = content
                    for _, k in ipairs(SHAPE) do out[#out + 1] = f(s[k]) end
                elseif content ~= last then
                    -- How many steps there are is up to the preset with the relative part.
                    out[#out + 1], last = content, content
                end
            end
            if not v.relLink and s.relative and s.relative ~= 0 then out[#out + 1] = "r" .. i .. ":" .. f(s.relative) end
        end
        for _, k in ipairs(WHOLE) do out[#out + 1] = f(v[k]) end
        out[#out + 1] = v.absLink or "-"
        out[#out + 1] = v.relLink or "-"
        out[#out + 1] = v.cooked and "c" or "-"
        return table.concat(out, " ")
    end

    local function near(a, b)
        if a == nil or b == nil then return a == b end
        return math.abs(a - b) <= 0.05
    end
    Value.near = near

    -- The same content, wherever it comes from. The link to a preset is compared separately.
    function Value.same(a, b)
        if #a.steps ~= #b.steps then return false end
        for i, s in ipairs(a.steps) do
            local t = b.steps[i]
            if not near(s.abs, t.abs) or not near(s.rel or 0, t.rel or 0) then return false end
        end
        return true
    end

    -- Whether two values look the same on stage. For a phaser that also takes its speed and shape.
    function Value.looksSame(a, b)
        if not Value.same(a, b) then return false end
        if #a.steps < 2 then return true end
        for _, key in ipairs({ "speed", "phase", "measure" }) do
            if not near(a[key], b[key]) then return false end
        end
        for i, s in ipairs(a.steps) do
            for _, key in ipairs(SHAPE) do
                if not near(s[key], b.steps[i][key]) then return false end
            end
        end
        return true
    end

    -- Also from the same preset. b can be nil.
    function Value.alike(a, b) return b ~= nil and a.link == b.link and Value.same(a, b) end

    -- The same for two values that are stored in cues. Their presets have to be the same, not the
    -- numbers in them. b can be nil.
    function Value.stored(a, b)
        if b == nil or a.absLink ~= b.absLink or a.relLink ~= b.relLink then return false end
        if not a.link and #a.steps ~= #b.steps then return false end
        for i = 1, math.max(#a.steps, #b.steps) do
            local s, t = a.steps[i] or {}, b.steps[i] or {}
            if not a.absLink then
                if s.integrated ~= t.integrated or not (s.integrated or near(s.abs, t.abs)) then return false end
            end
            if not a.relLink and not near(s.rel or 0, t.rel or 0) then return false end
        end
        return true
    end

    function Value.identical(a, b) return Value.alike(a, b) and a.active == b.active end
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
                term.from, term.to, term.range = from, to, true
            elseif rest:match("^%d[%d%.]*$") then
                term.from = rest
            else
                local name = rest:match('^"([^"]+)"$')
                if not name and kind == "Group" and rest ~= "" and not rest:find('"', 1, true)
                    and not lower(rest):find("%f[a-z]at%f[^a-z]") then
                    name = rest
                end
                if not name then fail("bad_argument", "Cannot read \"" .. p.text .. "\" as a fixture selection." .. HELP) end
                term.name = name
            end
            if term.name then
                term.text = kind .. ' "' .. term.name .. '"'
            elseif term.range then
                term.text = trim(kind .. " " .. term.from .. " Thru " .. term.to)
            else
                term.text = kind .. " " .. term.from
            end
            terms[#terms + 1] = term
        end
        if terms[1].op == "-" then fail("bad_argument", "A selection cannot start with -." .. HELP) end
        return terms
    end

    -- Fixtures and groups that are named one by one have to exist.
    function Selection.verify(terms)
        for _, t in ipairs(terms) do
            if not t.range and #Obj.list(t.text) == 0 then
                fail("not_found", t.text .. " does not exist.")
            end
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

    -- Whether all of these patch indices are selected. The cells of a selected fixture count too,
    -- even when only the fixture is listed.
    function Selection.holds(ctx, wanted)
        local now, fids = {}, {}
        for _, sf in ipairs(Selection.list()) do
            now[sf] = true
            local fid = Fixture.info(ctx, sf).fid
            if fid then fids[fid] = true end
        end
        for _, sf in ipairs(wanted) do
            if not now[sf] and not fids[Fixture.info(ctx, sf).parentFid or false] then return false end
        end
        return true
    end

    -- Selects one after the other: the console refuses one list that mixes fixtures and cells.
    -- The leading + matters. Without it the console adds to the selection only while the
    -- programmer has no active values, and starts a new selection as soon as it has some.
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
            if not Selection.holds(ctx, before) then
                fail("not_applied", "MA3 did not add " .. text .. " to the selection, it replaced what was selected. No values were set for these fixtures. "
                    .. "Use one group for them, or one look or call for each part.")
            elseif #texts > 1 and #Selection.list() == #before then
                ctx:warn(text .. " added no fixtures to the selection. Either there are none, or they were selected already.")
            end
        end)
        return Selection.list()
    end
end


-- =============================================================================
-- PROGRAMMER
-- =============================================================================

local Prog = {}
do
    -- Every value GetProgPhaser shows, on all channels, whether selected or not.
    -- It can include values of other users; see Prog.owner.
    function Prog.scan(ctx)
        local rows, active, n = {}, 0, Channel.count()
        for ui = 0, n do -- one more than needed, in case a console counts from 1
            local ok, d = pcall(GetProgPhaser, ui, false)
            if ok and type(d) == "table" then
                local v = Value.read(d)
                if not Value.empty(v) then
                    rows[ui] = v
                    if v.active then active = active + 1 end
                end
            end
            ctx:work(1)
        end
        return { rows = rows, count = countKeys(rows), active = active, channels = n }
    end

    -- Channels whose value is not exactly the same in the second scan.
    function Prog.difference(now, before)
        local out = {}
        for ui, v in pairs(now.rows) do
            local b = before.rows[ui]
            if not b or not Value.identical(v, b) then out[ui] = v end
        end
        return out
    end

    -- Whose value is it? The console does not tell, so this only claims what it can show:
    --   ours     set through this server since the last clear, and unchanged
    --   not ours still there right after our own ClearAll, and unchanged
    --   unknown  everything else
    function Prog.owner(ui, v)
        local mine = G.ours and G.ours[ui]
        if mine and Value.same(mine, v) then return "ours" end
        local left = G.leftAfterClear and G.leftAfterClear[ui]
        if left and Value.same(left, v) then return "not ours" end
        return "unknown"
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

local Seq = {}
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
        local h = seq.h and Obj.children(seq.h)[1]
        local kind = h and Obj.name(h) == "OffCue" and Obj.text(h, "TrigType")
        if not kind or not SELF[lower(kind)] then return nil end
        return { k = Seq.OFF, type = kind, time = Obj.time(h, "TrigTime") or 0 }
    end
    Seq.OFF = math.huge

    -- Whether the first cue comes after the last one.
    function Seq.wraps(seq) return setting(seq, "WrapAround") ~= false and not switchesOff(seq) end

    -- Whether the first cue releases everything, whichever cue that is. nil when it is unknown.
    function Seq.releasesFirst(seq)
        local v = setting(seq, "ReleaseFirstCue")
        if v ~= nil then return v end
        local first = Seq.cues(seq)[1]
        local text = first and Obj.text(first.h, "Release") or ""
        if text:find("<", 1, true) then return true end -- "<Yes>" means that the sequence says so
        if lower(text):find("yes", 1, true) then return nil end
        return false
    end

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

    local function active(seq)
        local ok, v = pcall(function() return seq.h:HasActivePlayback() end)
        return ok and v == true
    end

    -- Whether the sequence runs, and the number of its current cue.
    function Seq.playing(ctx, seq, quick)
        if not seq.h then return false end
        -- Right after a Go the console says "no" for a moment, so ask again.
        if not active(seq) then
            if quick then return false end
            ctx:pause(0.1)
            if not active(seq) then return false end
        end
        local cue = Seq.lastCue(seq.h)
        return true, cue and math.floor(Obj.no(cue) + 0.5) or nil, cue and Obj.name(cue) or nil
    end

    -- Where the sequence is, as a text to compare. The cue changes at once with a Go, before the
    -- console says that the sequence is running.
    function Seq.position(seq)
        if not seq.h then return "" end
        local cue = Seq.lastCue(seq.h)
        return tostring(active(seq)) .. " " .. tostring(cue and Obj.no(cue))
    end

    -- Other sequences that have cues with the same numbers, names and triggers. Perhaps they share
    -- them with this one.
    function Seq.lookalikes(ctx, seq)
        local out, mine, n = {}, Seq.cues(seq), #Obj.children(seq.h)
        for _, h in ipairs(#mine > 0 and Obj.children(Seq.pool(ctx)) or {}) do
            local s = { no = Obj.no(h), h = h }
            if s.no ~= seq.no and #Obj.children(h) == n and Obj.name(h) ~= BACKUP_SEQUENCE_NAME then
                local theirs = Seq.cues(s)
                local same = #theirs == #mine
                for i, c in ipairs(same and mine or {}) do
                    local d = theirs[i]
                    same = same and c.k == d.k and Obj.name(c.h) == Obj.name(d.h) and Obj.text(c.h, "TrigType") == Obj.text(d.h, "TrigType")
                end
                if same then out[#out + 1] = s end
            end
            ctx:work(1)
        end
        return out
    end
end

local Cue = {}
do
    Cue.TIMES = {
        { "fade_in", "CueInFade" }, { "fade_out", "CueOutFade" },
        { "delay_in", "CueInDelay" }, { "delay_out", "CueOutDelay" },
        { "snap_delay", "SnapDelay" },
    }
    -- What says how values track. Release: nothing from earlier cues tracks into this one. Break:
    -- later changes of earlier cues do not get past it.
    Cue.FLAGS = { { "release", "Release" }, { "break", "Break" }, { "assert", "Assert" } }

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

    -- A property that is only set for some cues: its text, or nil when it is not set. "<Yes>" is not
    -- set either: that comes from the sequence and goes to another cue when the first one changes.
    local UNSET = { [""] = true, no = true, none = true, off = true, ["false"] = true, ["0"] = true }
    function Cue.flag(h, name)
        local text = trim(Obj.text(h, name) or "")
        if UNSET[lower(text)] or text:find("<", 1, true) or text:match("^#[Ff]+$") or tonumber(text) == 0 then return nil end
        return text
    end

    -- Name, trigger, and the timing and command of each part, and how the values track.
    function Cue.props(h)
        local t = {
            name = Obj.name(h),
            trigger_type = Obj.text(h, "TrigType"),
            trigger_time = Obj.time(h, "TrigTime"),
            parts = Json.array({}),
        }
        for _, pair in ipairs(Cue.FLAGS) do t[pair[1]] = Cue.flag(h, pair[2]) end
        for _, p in ipairs(Cue.parts(h)) do
            local q = { part = p.no, name = Obj.name(p.h), tracking_distance = Cue.flag(p.h, "TrackingDistance") }
            for _, pair in ipairs(Cue.TIMES) do
                local v = Obj.time(p.h, pair[2])
                if type(v) == "number" then
                    q[pair[1]] = v
                elseif v then
                    -- Text means that it follows another time: an out fade of "None" is the in fade.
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
                    if type(key) == "number" and type(d) == "table" then
                        local v = Value.read(d)
                        if not Value.empty(v) then t.rows[tonumber(d.ui_channel_index) or key] = v end
                    end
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
        local hash = Hash.new()
        Hash.add(hash, Json.encode(props))
        return Hash.text(hash)
    end

    function Cue.valuesPrint(ctx, parts)
        local hash = Hash.new()
        for _, p in ipairs(parts) do
            Hash.add(hash, "part " .. p.no .. (p.own and " own" or "") .. (p.readable and "" or " unreadable") .. "\n")
            for _, ui in ipairs(sortedKeys(p.rows)) do
                Hash.add(hash, ui .. " " .. Value.canon(p.rows[ui]) .. "\n")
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
--   page: { k, release, breaks, parts = { { no, rows, upto } } }, cues and parts in ascending order
--     release: nothing from earlier cues tracks into this one
--     breaks:  edits of earlier cues do not get past this one, see Book.apply
--     upto:    number of the last cue that the values of the part track into, nil for no limit
-- Pages are read when they are needed, and never changed: an edit puts a new page into a new book.
-- So a page or a value that is in both books is known to be the same.
local Book = {}
do
    -- Stands for something that nobody knows. It looks different from everything but itself.
    function Book.unknown() return { steps = {}, unknown = true } end

    -- Whether two values look the same. Both can be nil.
    local function same(a, b)
        if a == b then return true end
        if not a or not b or a.unknown or b.unknown then return false end
        return Value.looksSame(a, b)
    end
    Book.same = same

    -- Tracking Distance of a part of cue k: a cue number, or "Δ+2.5" for so much more than its own
    -- number. Up to and with that cue its values track. A text that cannot be read counts as "only
    -- its own cue"; the second result is that text.
    local function limit(text, k)
        if not text then return nil end
        local before, n = trim(text):match("^(.-)(%d+%.?%d*)$")
        local far = n and math.floor(tonumber(n) * 1000 + 0.5)
        if before == "" then return far end
        if far and before:find("+", 1, true) then return k + far end
        return k, text
    end

    -- A page from parts as Cue.values returns them.
    --   flags: { release, breaks, [part number] = tracking distance }; nil: as it is in the show
    function Book.page(k, values, flags)
        local page = { k = k, parts = {}, release = flags and flags.release or false, breaks = flags and flags.breaks or false }
        for i, p in ipairs(values) do
            local rows = p.rows
            -- Which channels it has is unknown, so there is one that no other cue has.
            if not p.readable then rows = { [-(k * 1000 + p.no + 1)] = Book.unknown() } end
            local distance
            if flags then distance = flags[p.no] else distance = p.h and Cue.flag(p.h, "TrackingDistance") end
            local upto, strange = limit(distance, k)
            page.parts[i] = { no = p.no, rows = rows, count = countKeys(rows), upto = upto, strange = strange, readable = p.readable }
        end
        return page
    end

    -- The parts of a page. book.notes tells what came up: { limits, strange, unreadable }
    local function partsOf(ctx, book, page)
        if not page.parts then page.parts = Book.page(page.k, Cue.values(ctx, page.h)).parts end
        if not page.noted then
            page.noted = true
            for _, p in ipairs(page.parts) do
                if p.upto then book.notes.limits = book.notes.limits or page.k end
                if p.strange then book.notes.strange = page.k end
                if not p.readable then book.notes.unreadable = page.k end
            end
        end
        return page.parts
    end

    function Book.open(ctx, seq)
        local book = { tracks = Seq.tracks(seq), wraps = Seq.wraps(seq), first = Seq.releasesFirst(seq), pages = {}, notes = {} }
        for i, c in ipairs(Seq.cues(seq)) do
            local release, breaks = Cue.flag(c.h, "Release") ~= nil, Cue.flag(c.h, "Break") ~= nil
            book.pages[i] = { k = c.k, h = c.h, release = release, breaks = breaks }
            book.notes.breaks = book.notes.breaks or breaks
            -- Perhaps this is only how the console shows what the sequence does with its first cue.
            if i == 1 and release and book.first ~= false then book.borrowed = c.k end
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

    -- A new book with another page for cue k, or without one.   book.other: see Book.kept
    function Book.with(book, k, page)
        local pages = {}
        for _, old in ipairs(book.pages) do
            if old.k > k and page then pages[#pages + 1], page = page, nil end
            if old.k ~= k then pages[#pages + 1] = old end
        end
        if page then pages[#pages + 1] = page end
        return { tracks = book.tracks, wraps = book.wraps, first = book.first, borrowed = book.borrowed, other = book.other,
            notes = book.notes, pages = pages }
    end

    -- How the console may understand the sequence. The first way is the best guess. The others are
    -- there when something is not certain, so that an edit can be checked for all of them:
    --   own:    a "Yes" at the first cue is its own, so it stays when another cue becomes the first
    --   round:  the sequence went from its last cue to the first one, which did not release
    --   breaks: a tracking break stops everything. It can have a filter, which cannot be read
    --   limits: tracking distances count as they were read
    function Book.ways(book)
        local out = { { own = true, round = false, breaks = true, limits = true } }
        local function also(key, value)
            for i = 1, #out do
                local way = {}
                for name, v in pairs(out[i]) do way[name] = v end
                way[key] = value
                out[#out + 1] = way
            end
        end
        if book.borrowed then also("own", false) end
        if book.wraps and book.tracks and book.first ~= true then also("round", true) end
        if book.notes.breaks then also("breaks", false) end
        -- The last one, because this turns up while pages are read. The others keep their place then.
        if book.notes.limits then also("limits", false) end
        return out
    end

    -- Whether nothing from before this page tracks into it.
    local function stops(book, page, way)
        return not book.tracks or (page.release and (way.own or page.k ~= book.borrowed))
    end

    local function push(state, ui, entry)
        -- Without a limit nothing below this value can be seen again.
        if not entry.upto or not state[ui] then state[ui] = { entry } else table.insert(state[ui], entry) end
    end

    -- Adds the values of a page to a state: { [channel] = { { v, k, part, upto }, ... } }, the
    -- newest one last.   channels: only these, nil for all
    local function add(ctx, book, page, state, channels, way)
        for _, p in ipairs(partsOf(ctx, book, page)) do
            local n = 0
            local function one(ui, v) push(state, ui, { v = v, k = page.k, part = p.no, upto = way.limits and p.upto or nil }) end
            if channels then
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

    -- The value that a channel has in cue k: { v, k, part }, or nil.
    local function visible(list, k)
        for i = list and #list or 0, 1, -1 do
            local e = list[i]
            if e.k == k or not e.upto or e.upto >= k then return e end
        end
        return nil
    end

    -- The state in cue k. Only reads as many cues as it needs.
    local function stateAt(ctx, book, k, channels, way)
        local pages, at = book.pages, 0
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
                    if not (way.limits and p.upto) then
                        if countKeys(need) < p.count then
                            for ui in pairs(need) do if p.rows[ui] then need[ui] = nil end end
                        else
                            for ui in pairs(p.rows) do need[ui] = nil end
                        end
                    end
                end
            end
            return stops(book, pages[i], way) or (need ~= nil and next(need) == nil)
        end
        local ended = false
        for i = at, 1, -1 do
            if not (pages[i].k < k and not book.tracks) then ended = take(i, false) end
            if ended or not book.tracks then ended = true break end
        end
        if not ended and way.round then
            for i = #pages, at + 1, -1 do if take(i, true) then break end end
        end
        local state, last = {}, pages[#pages]
        for j = #path, 1, -1 do
            local page = pages[path[j].i]
            if not path[j].old then
                add(ctx, book, page, state, channels, way)
            else
                -- Of the last round, what still counted in the last cue.
                local passed = {}
                add(ctx, book, page, passed, channels, way)
                for ui, list in pairs(passed) do
                    for _, e in ipairs(list) do
                        if not e.upto or e.upto >= last.k then push(state, ui, { v = e.v, k = e.k, part = e.part }) end
                    end
                end
            end
        end
        return state
    end

    -- What cue k looks like: { [channel] = { v, k, part } } with the cue and part that a value comes
    -- from.   channels: only these, nil for all
    function Book.look(ctx, book, k, channels, way)
        local out = {}
        for ui, list in pairs(stateAt(ctx, book, k, channels, way or Book.ways(book)[1])) do out[ui] = visible(list, k) end
        return out
    end

    local function newPart(p, rows)
        return { no = p.no, rows = rows, count = countKeys(rows), upto = p.upto, strange = p.strange, readable = p.readable ~= false }
    end

    -- The page of cue k after a store to one of its parts.   rows: { [channel] = value }
    function Book.stored(ctx, book, k, no, mode, rows)
        local old = Book.find(book, k)
        local page, there = { k = k, release = old ~= nil and old.release, breaks = old ~= nil and old.breaks, parts = {} }, false
        for _, p in ipairs(old and partsOf(ctx, book, old) or {}) do
            local new = {}
            if p.no ~= no or mode ~= "overwrite" then
                -- What is stored leaves the other parts.
                for ui, v in pairs(p.rows) do if not rows[ui] then new[ui] = v end end
            end
            if p.no == no then
                there = true
                for ui, v in pairs(rows) do new[ui] = v end
            elseif p.no > no and not there then
                there = true
                page.parts[#page.parts + 1] = newPart({ no = no }, rows)
            end
            page.parts[#page.parts + 1] = newPart(p, new)
            ctx:work(p.count // 4)
        end
        if not there then page.parts[#page.parts + 1] = newPart({ no = no }, rows) end
        return page
    end

    -- How the console sees the cues when it stores something: nothing was played yet.
    local function asStored(way)
        local out = {}
        for name, v in pairs(way) do out[name] = v end
        out.round = false
        return out
    end

    -- The page behind a store with Cue Only: the console writes into it what these channels
    -- looked like there. For a channel without a value nobody knows what it writes: a default
    -- value, or nothing. Neither when the store goes to another sequence with the same cues, where
    -- they track in another way (book.other).
    --   book: the sequence before the store;  page: this cue as it is by then
    -- Returns the page, and whether something of it is a guess.
    function Book.kept(ctx, book, page, rows, way)
        local old = Book.look(ctx, book, page.k, rows, asStored(way))
        local new = { k = page.k, release = page.release, breaks = page.breaks, parts = {} }
        local missing, unknown, any = {}, Book.unknown(), false
        for ui in pairs(rows) do missing[ui] = old[ui] and not book.other and old[ui].v or unknown end
        if book.other then book.notes.guessed = true end
        for _, p in ipairs(partsOf(ctx, book, page)) do
            for ui in pairs(p.rows) do missing[ui] = nil end
        end
        local guess = false
        for i, p in ipairs(partsOf(ctx, book, page)) do
            local all = p.rows
            if i == 1 and next(missing) ~= nil then
                all, any = {}, true
                for ui, v in pairs(p.rows) do all[ui] = v end
                for ui, v in pairs(missing) do all[ui], guess = v, guess or v == unknown end
            end
            new.parts[i] = newPart(p, all)
        end
        return any and new or page, guess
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
        local round = before.wraps and before.tracks and before.first ~= true and (a and a.k) ~= (b and b.k)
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

    -- The book after one step of an edit, see Stage. Cues behind it with a tracking break look as
    -- before: the console writes the old values into them, as with Cue Only.
    function Book.apply(ctx, book, step, way)
        if not step.edit then return book end
        local after = step.edit(book, way)
        if not way.breaks or not book.notes.breaks then return after end
        local channels, straight = Book.changed(ctx, book, after), asStored(way)
        for _, page in ipairs(after.pages) do
            if page.breaks and page.k > step.k then
                local rows, n = channels, 1
                -- What gets there is only known when this is the sequence that is edited.
                if not book.other then rows, n = Book.differences(ctx, book, after, page.k, channels, straight) end
                if n > 0 then
                    local new, guess = Book.kept(ctx, book, page, rows, way)
                    after, book.notes.guessed = Book.with(after, page.k, new), book.notes.guessed or guess
                end
            end
        end
        return after
    end

    -- Numbers of the cues with a tracking break that a change of these channels in cue k can reach.
    function Book.breaksBehind(ctx, book, k, channels)
        local out, open = {}, {}
        for ui in pairs(channels) do open[ui] = true end
        for _, page in ipairs(book.notes.breaks and book.tracks and book.pages or {}) do
            if page.k > k then
                if page.release and page.k ~= book.borrowed then break end
                for _, p in ipairs(partsOf(ctx, book, page)) do
                    for ui in pairs(not p.upto and open or {}) do if p.rows[ui] then open[ui] = nil end end
                    ctx:work(p.count // 4 + 1)
                end
                if next(open) == nil then break end
                if page.breaks then out[#out + 1] = page.k end
            end
        end
        return out
    end

    -- The cues behind cue k that look different afterwards, for an answer. nil when there are none.
    --   except: channels that do not count
    function Book.later(ctx, before, after, k, except)
        local changed, last = Book.changed(ctx, before, after)
        for ui in pairs(except or {}) do changed[ui] = nil end
        if next(changed) == nil then return nil end
        local way, out = Book.ways(before)[1], Json.array({})
        local a, b = stateAt(ctx, before, k, changed, way), stateAt(ctx, after, k, changed, way)
        for _, e in ipairs(pairsOf(before, after)) do
            if e.k > k then
                if e.before then
                    if stops(before, e.before, way) then a = {} end
                    add(ctx, before, e.before, a, changed, way)
                end
                if e.after then
                    if stops(after, e.after, way) then b = {} end
                    add(ctx, after, e.after, b, changed, way)
                end
                local different = false
                for ui in pairs(changed) do
                    local x, y = visible(a[ui], e.k), visible(b[ui], e.k)
                    if not same(x and x.v, y and y.v) then
                        different = true
                    elseif e.k >= last and (not x or not x.upto) and (not y or not y.upto) and #(a[ui] or {}) < 2 and #(b[ui] or {}) < 2 then
                        changed[ui] = nil -- from here on it is the same in both
                    end
                end
                if different and e.before and e.after then out[#out + 1] = cueText(e.k) end
                if next(changed) == nil then break end
            end
        end
        return #out > 0 and out or nil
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
--   edit:    function(book, way) that returns the book afterwards, see Book. nil when the values are
--            not known yet, or when they stay as they are
--   perhaps: nobody knows whether the console does this step
local Stage = {}
do
    -- Units of work that one frame can take without anybody noticing, see Ctx:work.
    local ONE_LOOK = 3 * FRAME_UNITS
    local MANY = 5000

    -- Whether two sequences share their cues ("Assign Sequence 1 At Sequence 2"): then an edit of
    -- one changes the other as well. The console has no property for that, so this compares the
    -- values of two that look alike.
    local function sharesCues(ctx, a, b)
        local mine, theirs, n = Seq.cues(a), Seq.cues(b), 0
        for i, c in ipairs(mine) do
            -- Both at the same moment, or an edit in between would look like a difference.
            local parts = theirs[i] and ctx:atOnce(function()
                local own = Cue.values(ctx, c.h)
                return Cue.sameValues(own, Cue.values(ctx, theirs[i].h)) and own
            end)
            if not parts then return false end
            n = n + Cue.count(parts)
            if n > MANY then break end
            ctx:work(1)
        end
        return true
    end

    -- Sequences that perhaps share their cues with this one. They are looked up once per request:
    -- later on an edit can be half done.
    local function lookalikes(ctx, seq)
        if not seq.h then return {} end
        ctx.lookalikes = ctx.lookalikes or {}
        ctx.lookalikes[seq.no] = ctx.lookalikes[seq.no] or Seq.lookalikes(ctx, seq)
        return ctx.lookalikes[seq.no]
    end

    -- The sequence, and those that run now and share their cues with it.
    local function sequences(ctx, seq)
        local out = { seq }
        ctx.shares = ctx.shares or {}
        for _, other in ipairs(lookalikes(ctx, seq)) do
            if Seq.playing(ctx, other, true) then
                local key = seq.no .. " " .. other.no
                if ctx.shares[key] == nil then ctx.shares[key] = sharesCues(ctx, seq, other) end
                if ctx.shares[key] then out[#out + 1] = other end
            end
        end
        return out
    end

    -- How many values of cue "at" these steps change on their way: at most, and for certain. The third
    -- result is true when they only do that after the sequence went round once.
    --   edited: the sequence that is edited, when it is another one with the same cues
    --   done:   the steps that are made before them, in a dry run of several cues
    local function reach(ctx, seq, edited, at, steps, done)
        local start = Book.open(ctx, seq)
        start.other = edited ~= nil and (Seq.tracks(edited) ~= start.tracks or Seq.releasesFirst(edited) ~= start.first)
        local most, sure, straight = 0, math.huge, false
        local i, way = 1, Book.ways(start)[1]
        while way do
            local before = start
            for _, step in ipairs(done or {}) do before = Book.apply(ctx, before, step, way) end
            local book, here, certain = before, 0, 0
            for _, step in ipairs(steps) do
                if step.edit then
                    book = Book.apply(ctx, book, step, way)
                    local _, n = Book.differences(ctx, before, book, at, (Book.changed(ctx, before, book)), way)
                    here = math.max(here, n)
                    if not step.perhaps then certain = math.max(certain, n) end
                end
            end
            most, sure, straight = math.max(most, here), math.min(sure, certain), straight or (here > 0 and not way.round)
            i = i + 1
            way = Book.ways(start)[i]
        end
        return most, start.notes.guessed and 0 or sure, not straight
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
    --   more.done:    steps that will be done by then, see reach
    --   more.quick:   do not wait in case the sequence was started this very moment
    function Stage.effect(ctx, seq, steps, more)
        more = more or {}
        for i, s in ipairs(sequences(ctx, seq)) do
            local playing, current = Seq.playing(ctx, s, more.quick or i > 1)
            if playing then
                local head = "Sequence " .. s.no .. (i > 1 and ", which has the same cues as sequence " .. seq.no .. "," or "") .. " is running"
                if not current then return head .. ", and its current cue cannot be read" end
                head = head .. " in cue " .. cueText(current)
                for _, step in ipairs(steps) do
                    if step.k == current and step.touches then
                        return head .. (step.trigger == false and ", which is the cue you want to delete" or ", which is the cue you are changing")
                    end
                end
                local most, sure, round = reach(ctx, s, i > 1 and seq or nil, current, steps, more.done)
                if most > 0 then
                    local n = sure > 0 and sure or most
                    return head .. ", where this " .. (sure > 0 and "would" or "could") .. " change " .. n .. (n == 1 and " value" or " values")
                        .. (n < most and " (perhaps " .. most .. ")" or "") .. " by tracking" .. (round and " when the sequence has gone round once" or "")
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
            fail("would_change_stage", effect .. ". This would change the stage output now, so it was not done. "
                .. "Wait until the sequence is elsewhere, or pass allow_live=True if the operator agrees.")
        end
    end

    -- Where everything is that such a sentence depends on, as a text to compare.
    local function position(ctx, seq)
        local out = { Seq.position(seq) }
        for _, s in ipairs(lookalikes(ctx, seq)) do out[#out + 1] = s.no .. " " .. Seq.position(s) end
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
    function Stage.ready(ctx, seq, watched, effect, allowLive)
        for _ = 1, 5 do
            local at, before = position(ctx, seq), ctx.total
            if effect and not allowLive then Stage.stopIfLive(effect()) end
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
                if not effect or allowLive then return true end
                if position(ctx, seq) ~= at then return false end
                -- Another cue can have changed since, and with it what tracks where.
                if short then Stage.stopIfLive(effect(true)) end
                return true
            end)
            if still then return end
        end
        fail("changed", "Sequence " .. seq.no .. " went on every time I looked whether this would change the stage, so nothing was changed. "
            .. "Try again when it stays in a cue.", { retry_safe = true })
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

    -- An entry that has a number already goes on: another part of the same change follows.
    function Log.begin(ctx, entry)
        entry.state = "started"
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
        entry.state = state or "done"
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

    -- Newest first. Reads the file, so it also knows changes from before a restart.
    function Log.all(ctx)
        local byId, order = {}, {}
        local function add(e)
            if type(e) ~= "table" or not e.id then return end
            if not byId[e.id] then order[#order + 1] = e.id end
            byId[e.id] = e
        end
        for line in (Files.read(Files.changes) or ""):gmatch("[^\n]+") do
            add((Json.decode(line)))
            ctx:work(20)
        end
        for _, e in ipairs(G.changes) do add(e) end
        for _, id in ipairs(order) do byId[id].undone_by = nil end
        for i = #order, 1, -1 do -- from the newest on: an undo counts as long as it is not undone itself
            local e = byId[order[i]]
            local target = e.undo_of and byId[e.undo_of]
            if target and e.state == "done" and not e.undone_by then target.undone_by = e.id end
        end
        local out = {}
        for i = #order, 1, -1 do out[#out + 1] = byId[order[i]] end
        return out
    end

    function Log.find(ctx, id)
        for _, e in ipairs(Log.all(ctx)) do
            if e.id == id then return e end
        end
        fail("not_found", "There is no change \"" .. tostring(id) .. "\" in the change log.")
    end
end


-- =============================================================================
-- PREVIEW: PROGRAMMING THAT NOBODY SEES ON STAGE
-- =============================================================================

-- In Preview the console uses a separate programmer without output. Preview belongs to the
-- user profile, so a colleague with a profile of their own is not affected.
--
-- Rules, because one page of the manual says that the whole session shares one Preview
-- programmer, and because the console can show values that belong to another user:
--   * start only when nothing unexpected is in the Preview programmer
--   * never clear anything that was not put there by this request
--   * never send a command when the console is not in Preview any more
--   * always leave again, also after an error or when the operator stops the agent
local Preview = {}

-- After these errors nothing else may be tried.
local ENDS = { locked = true, stopped = true, left_preview = true, wrong_user = true, show_changed = true }

do
    local LEFT = "Somebody switched Preview off at this station while I was working in it, so I stopped before anything went to the stage."

    function Preview.name()
        local ok, v = pcall(function() return CurrentEnvironment().name end)
        return ok and v ~= nil and trim(v) or nil
    end

    function Preview.active() return Preview.name() == "Preview" end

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
        return ctx:waitFor(2, function() return Preview.name() == want end)
    end

    local alike = Value.alike

    -- Goes into Preview. live: what is visible outside. Returns what is visible inside, how many
    -- of these values are not visible outside, and for how many of those there is another value
    -- outside.
    local function enter(ctx, live)
        if not switch(ctx, true) then
            fail("preview_failed", "The console did not switch to Preview. Nothing was changed.")
        end
        local function read()
            local scan, strange, covered = Prog.scan(ctx), 0, 0
            for ui, v in pairs(scan.rows) do
                if not alike(v, live.rows[ui]) then
                    strange = strange + 1
                    if live.rows[ui] then covered = covered + 1 end
                end
            end
            return scan, strange, covered
        end
        local scan, strange, covered = read()
        if strange == 0 and scan.count > 0 then
            -- The same as outside. These are values of another user, or copies of the live
            -- programmer ("Transfer Programmer"), and copies must not end up in the cue.
            if not Preview.active() then fail("left_preview", LEFT) end
            ctx:cmd("ClearAll")
            ctx:pause()
            scan, strange, covered = read()
        end
        return scan, strange, covered
    end

    -- See clean. The console is in Preview, and ctx.guard watches that it stays there.
    local function takeOut(ctx, touched, known, mine)
        local foreign, attributes, fixtures, before = 0, {}, {}, Prog.scan(ctx).rows
        for ui, v in pairs(before) do
            local c = Channel.info(ctx, ui)
            if touched[c.sf] then
                attributes[c.attribute], fixtures[c.sf] = true, true
            elseif not alike(v, known[ui]) then
                foreign = foreign + 1
            end
        end
        if foreign == 0 then
            ctx:cmd("ClearAll")
        elseif next(fixtures) ~= nil then
            -- Somebody else has values in here, so only take ours out.
            local texts = {}
            fixtures = sortedKeys(fixtures)
            for _, sf in ipairs(fixtures) do
                local f = Fixture.info(ctx, sf)
                texts[#texts + 1] = "Fixture " .. (f.fid or tostring(f.parentFid) .. "." .. tostring(f.cell))
            end
            Selection.each(ctx, texts)
            -- With nothing selected this would release the attributes on every fixture.
            if #Selection.list() == 0 or not Selection.holds(ctx, fixtures) then
                return "the fixtures could not be selected to clear them"
            end
            local names = {}
            for _, a in ipairs(sortedKeys(attributes)) do
                names[#names + 1] = '"' .. a .. '"'
                if #names == 30 then
                    ctx:cmd("Off Attribute " .. table.concat(names, " + "))
                    names = {}
                end
            end
            if #names > 0 then ctx:cmd("Off Attribute " .. table.concat(names, " + ")) end
            ctx:cmd("ClearSelection")
        end
        ctx:pause()
        local left = 0
        mine = mine or before
        for ui, v in pairs(Prog.scan(ctx).rows) do
            if touched[Channel.info(ctx, ui).sf] and not alike(v, known[ui]) then
                local m = mine[ui]
                -- ClearAll empties our programmer, so after it only an exact match is suspicious.
                if (m and Value.same(m, v)) or (not m and foreign > 0) then left = left + 1 end
            end
        end
        if left > 0 then return left .. " values could not be cleared from the Preview programmer", left end
        return nil
    end

    -- Takes the values of this request out of the Preview programmer.
    --   touched: patch indices of the fixtures that were used
    --   known:   what was visible before, so it is not ours
    --   mine:    [channel] = value that was put in. Without it everything on these fixtures counts
    -- Returns nil, or what went wrong and how many values are left.
    local function clean(ctx, touched, known, mine)
        local left = "the console left Preview before the values in it could be cleared"
        if not Preview.active() and not switch(ctx, true) then return left end
        -- Somebody can switch it off at any time, and then ClearAll would empty the live programmer.
        ctx.guard = function()
            if not Preview.active() then fail("left_preview", left) end
        end
        local ok, problem, count = pcall(takeOut, ctx, touched, known, mine)
        ctx.guard = nil
        if not ok then return type(problem) == "table" and problem.message or tostring(problem) end
        return problem, count
    end

    function Preview.needClean()
        if Preview.journal() then
            fail("needs_recovery", "An earlier edit was interrupted and may have left values in the Preview programmer. Nothing was changed. Run ma3_recover first.")
        end
        local env = Preview.name()
        if env == nil then fail("unreadable", "The console does not tell whether it is in Preview, so nothing was changed.") end
        if env ~= "Normal" then
            fail("in_preview", "This station is already in " .. env .. ", and not because of me. Nothing was changed. Leave it at the console (Preview Off), then try again.",
                { retry_safe = true })
        end
        Profile.check()
    end

    -- Runs body(pv) inside Preview and always cleans up. The body calls
    --   pv.touch(set)  before it changes fixtures (patch indices)
    --   pv.put(ui, v)  for every value that it put in
    --   pv.clear()     to empty the programmer for its next edit
    --   made: function that tells what the body has done so far, for when the cleanup fails
    -- Returns the result of the body, and whether the live programmer is the same as before.
    function Preview.run(ctx, what, body, made)
        Preview.needClean()
        ctx.step = "reading the programmer"
        local before = Prog.scan(ctx)
        local journal = { request = ctx.id, client = ctx.clientName, user = G.user, what = what, started = os.date("%Y-%m-%d %H:%M:%S"), touched = Json.array({}) }
        if not writeJournal(journal) then
            fail("unwritable", "The recovery file cannot be written (" .. Files.journal .. "), so nothing was changed.")
        end

        local pv = { start = {} }
        local touched, mine, ready = {}, {}, false
        function pv.touch(set)
            for sf in pairs(set) do
                if not touched[sf] then
                    touched[sf] = true
                    table.insert(journal.touched, sf)
                end
            end
            writeJournal(journal)
        end
        function pv.put(ui, v) mine[ui] = v end
        function pv.clear()
            for ui, v in pairs(Prog.scan(ctx).rows) do
                if not touched[Channel.info(ctx, ui).sf] and not alike(v, pv.start[ui]) then
                    fail("preview_in_use", "Somebody else put values into the Preview programmer while I was working in it, so I stopped instead of clearing them.")
                end
            end
            ctx:cmd("ClearAll")
        end

        local result
        local ok, err = pcall(function()
            for attempt = 1, 5 do
                ctx.step = "entering Preview"
                local start, strange, covered = enter(ctx, before)
                pv.start = start.rows
                if strange == 0 then break end
                if attempt == 5 then
                    fail("preview_in_use", "In Preview there are " .. strange .. " values that are not from me, so nothing was changed or cleared. "
                        .. (covered == strange
                            and "Outside of Preview the same channels have other values. If those are yours, clear them with ma3_clear_programmer and try again: they can hide values of another user. "
                            .. "Otherwise somebody is working in Preview, or is changing values right now."
                            or "Somebody is working in Preview, or is changing values right now. Try again in a moment."), { retry_safe = true })
                end
                -- A colleague may just be turning an encoder. Look again.
                if not switch(ctx, false) then fail("preview_failed", "The console did not leave Preview. Nothing was changed.") end
                ctx:pause(0.2 * attempt)
                before = Prog.scan(ctx)
            end
            ready = true
            ctx.guard = function()
                if not Preview.active() then fail("left_preview", LEFT) end
            end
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
        if ready then try(clean, ctx, touched, pv.start, mine) end
        if Preview.name() ~= "Normal" then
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
        local after = Prog.scan(ctx)
        ctx.cleaning = false
        local same = next(Prog.difference(after, before)) == nil and next(Prog.difference(before, after)) == nil
        return result, same
    end

    -- Clears what an interrupted request left behind.
    function Preview.recover(ctx)
        local journal = Preview.journal()
        if not journal then
            G.needsRecovery = nil
            if Preview.active() then
                fail("in_preview", "This station is in Preview, but not because of an interrupted edit. Leave it at the console with Preview Off.")
            end
            return { recovered = false, message = "There is nothing to recover: no edit was interrupted." }
        end
        if journal.damaged then
            fail("unreadable", "The recovery file is damaged. Check the Preview programmer at the console (Preview On, look, ClearAll, Preview Off), then empty "
                .. Files.journal .. ".")
        end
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
        local touched = {}
        for _, sf in ipairs(journal.touched or {}) do touched[tonumber(sf)] = true end
        local problem, left
        if next(touched) ~= nil then
            -- What can be seen outside Preview too is not from the interrupted edit.
            if Preview.active() and not switch(ctx, false) then fail("cleanup_failed", "The console does not leave Preview.") end
            local live = Prog.scan(ctx)
            if not switch(ctx, true) then fail("preview_failed", "The console did not switch to Preview.") end
            local known = {}
            for ui, v in pairs(Prog.scan(ctx).rows) do
                if alike(v, live.rows[ui]) then known[ui] = v end
            end
            problem, left = clean(ctx, touched, known, nil)
        end
        if Preview.name() ~= "Normal" and not switch(ctx, false) then
            fail("cleanup_failed", "The console does not leave Preview. Press Prvw at the console.")
        end
        ctx.cleaning = false
        if problem and not left then fail("cleanup_failed", "The recovery did not finish: " .. problem .. ".") end
        if left then
            ctx:warn(left .. " values on the fixtures of that edit are still visible in Preview. Either they belong to another user, or MA3 did not clear them. "
                .. "Please look at the Preview programmer at the console.")
        end
        dropJournal()
        return { recovered = true, interrupted = journal.what, started = journal.started,
            message = "The Preview programmer was cleaned up. Read the cue again before you repeat the edit: " .. tostring(journal.what) .. "." }
    end
end


-- =============================================================================
-- BACKUPS
-- =============================================================================

-- Before a cue is overwritten, merged into or deleted, it is copied to the sequence
-- "MCP Backup". Nothing is changed when the copy is not the same as the original.
local Backup = {}
do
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
        local copied, why = pcall(function()
            ctx:cmd("Copy " .. Cue.address(seq, k) .. " At " .. Cue.address(b, free * 1000)
                .. ' /CopyCueSource "Content" /NoConfirmation')
        end)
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

    -- Writes a text property that may contain quotes, which the command line cannot take.
    -- Returns whether the console kept exactly this text.
    function Edit.text(ctx, h, address, property, value)
        local function same() return (Obj.text(h, property) or "") == value end
        if same() then return true end
        -- The command line would replace a $variable by its content.
        if not value:find('["$' .. CONTROL .. "]") then return set(ctx, h, address, property, value, same) end
        ctx.touched = true
        pcall(function() h:Set(property, value) end)
        ctx:pause()
        return same()
    end

    -- Makes a time follow another one again, as an out fade follows the in fade until it is set.
    --   shown: how the console writes that ("CueTiming"). The manual calls it "None".
    function Edit.unsetTime(ctx, h, address, property, shown)
        local function same(x) return Obj.text(x, property) == shown end
        return set(ctx, h, address, property, "None", same) or set(ctx, h, address, property, shown, same)
    end

    -- Sets a property that only some cues have, see Cue.flag. "" takes it away again; how the
    -- console calls that is not documented for all of them. Returns whether it worked.
    function Edit.flag(ctx, h, address, property, value)
        local function same(x) return (Cue.flag(x, property) or "") == value end
        for _, text in ipairs(value ~= "" and { value } or { "No", "None", "" }) do
            if same(h) then return true end
            if not text:find('["$' .. CONTROL .. "]") then set(ctx, h, address, property, text, same) end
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
        local taken = set(ctx, part, Cue.address(seq, k, partNo), "Name", name, function(h) return lower(Obj.name(h) or "") == lower(name) end)
        if not taken then ctx:warn("The console named it \"" .. tostring(Obj.name(part)) .. "\" instead of \"" .. name .. "\".") end
        return Obj.name(part)
    end

    -- What a store may not depend on in this user's store settings.
    function Edit.checkStorePreferences(ctx)
        local ok, prefs = pcall(function() return CurrentProfile().StorePreferences end)
        if not ok or not prefs then return end
        local look = lower(Obj.text(prefs, "StoreLook") or "no")
        if look ~= "no" and look ~= "off" and look ~= "false" and look ~= "0" then
            fail("store_settings", "The store setting \"Look\" is on for this user. MA3 would store every fixture that gives light, not just these values. Switch it off at the console first.")
        end
        local shield = lower(Obj.text(prefs, "TrackingShield") or "off")
        if shield ~= "off" and shield ~= "no" and shield ~= "" and shield ~= "none" then
            ctx:warn("The store setting \"Tracking Shield\" is on for this user, so MA3 may also write to the following cue.")
        end
    end

    -- One Store command for a cue or a part.
    --   mode: nil for something new, "merge" or "overwrite" for something that exists
    -- With "On" the next cue would only keep the values it had. "OnDefaultNew" also stops
    -- attributes that no earlier cue uses, by writing their default value into the next cue.
    -- Only sends the command. A pause has to follow before anything is read back.
    function Edit.store(ctx, seq, k, partNo, mode, cueOnly)
        local text = "Store " .. Cue.address(seq, k, partNo)
        if mode == "merge" then text = text .. " /Merge" elseif mode == "overwrite" then text = text .. " /Overwrite" end
        text = text .. ' /CueOnly "' .. (cueOnly and "OnDefaultNew" or "Off") .. '" /Programmer /Active /NoConfirmation'
        ctx:cmd(text, true)
    end

    -- Reads the cue back and compares it with what should be in it.
    --   expected: { [channel] = { value, link, optional } }
    --     value:    what the cue has to hold; nil when another user's value hid it
    --     link:     address of the preset it has to follow
    --     optional: it may belong to another user, so it need not be in the cue
    --   before:   the rows of this part before the store, {} for a new one
    --   others:   values of other users that were visible on the fixtures of this edit. One of
    --             ours can be hidden behind them.
    -- Returns the snapshot and what was found. foreign: the channels that do not belong to this edit
    function Edit.verify(ctx, seq, k, partNo, expected, before, mode, others)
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
        local function extra(ui) r.extra, r.foreign[ui] = r.extra + 1, true end
        if not snap then r.cueMissing = true return nil, r end
        local function theirs(ui, s) return others[ui] ~= nil and Value.same(s, others[ui]) end
        for _, p in ipairs(snap.parts) do
            if p.no == partNo then r.readable = p.readable r.own = p.own end
        end
        local rows = Cue.rowsOf(snap, partNo)
        r.stored = countKeys(rows)
        for ui, e in pairs(expected) do
            local s = rows[ui]
            if not s then
                if e.optional then r.skipped = r.skipped + 1 else r.missing = r.missing + 1 end
            elseif e.value and not Value.same(e.value, s) then
                if e.optional then r.unsure = r.unsure + 1 else r.different = r.different + 1 end
            elseif e.link and not Value.follows(s, e.link) then
                if e.value then r.unlinked = r.unlinked + 1
                elseif theirs(ui, s) then extra(ui)
                else r.unsure = r.unsure + 1 end
            end
            ctx:work(1)
        end
        for ui, s in pairs(rows) do
            if not expected[ui] and not s.cooked then
                local b = mode == "merge" and before[ui] or nil
                local known = b and Value.same(b, s)
                if not known and (others[ui] == nil or theirs(ui, s)) then extra(ui) end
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

-- Times inside value data can come as fixed point numbers.
local function valueTime(n)
    if n == nil or n == 0 then return nil end
    if math.abs(n) > 1048576 then n = n / 16777216 end
    return round(n)
end

-- Channel values as they go into an answer, in channel order.
local function rowsOut(ctx, rows, more)
    local out = Json.array({})
    for _, ui in ipairs(sortedKeys(rows)) do
        local v, c = rows[ui], Channel.info(ctx, ui)
        local r = { sf = c.sf, fixture = c.fixture, name = c.name, attribute = c.attribute }
        if #v.steps == 1 then
            r.value = round(v.steps[1].abs)
            if v.steps[1].rel and v.steps[1].rel ~= 0 then r.relative = round(v.steps[1].rel) end
        else
            r.steps = Json.array({})
            for i, s in ipairs(v.steps) do
                r.steps[i] = { value = round(s.abs), relative = s.rel and s.rel ~= 0 and round(s.rel) or nil, preset = Preset.label(ctx, s.integrated, s.preset) }
            end
            r.speed = v.speed
        end
        r.fade, r.delay = valueTime(v.fade), valueTime(v.delay)
        r.preset = Preset.label(ctx, v.link, v.linkHandle)
        if v.relLink ~= v.link then r.relative_preset = Preset.label(ctx, v.relLink, v.relHandle) end
        if v.cooked then r.recipe = true end
        if more then more(r, ui, v) end
        out[#out + 1] = Json.raw(Json.encode(r))
        ctx:work(3)
    end
    return out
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
        mode = mode, showfile = Station.network("ShowFile"), environment = Preview.name(),
        user = Station.user(), station = Station.network("HostName"),
        ignored_at_start = G.ignoredAtStart, last_change = G.lastChange, live_programmer = lease,
        requests = G.requests, folder = Files.dir,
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
    read("environment", Preview.name)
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

local function childList(ctx, h)
    local out = Json.array({})
    local children = Obj.children(h)
    for i, c in ipairs(children) do
        if i > MAX_CHILDREN then break end
        local no = Obj.no(c)
        if Obj.class(c) == "Cue" and no then no = no / 1000 end
        out[#out + 1] = { no = no, name = Obj.name(c), class = Obj.class(c) }
        ctx:work(3)
    end
    return out, #children
end

operation("obj.query", "read", "the query", function(_, a)
    local h = Obj.one(a.address)
    return { name = Obj.name(h), class = Obj.class(h), addr = Obj.addr(h), child_count = #Obj.children(h) }
end)

operation("obj.children", "read", "the query", function(ctx, a)
    local list, n = childList(ctx, Obj.one(a.address))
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
    local h = Obj.one(a.address)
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
    local h = Obj.one(a.address)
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
    local sf = Fixture.find(ctx, fid)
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

local function channelOf(sf, attrIndex)
    local ok, ui = pcall(function() return GetUIChannelIndex(sf, attrIndex) end)
    return ok and tonumber(ui) or nil
end

local function progRow(ui)
    local ok, d = pcall(GetProgPhaser, ui, false)
    if not ok or type(d) ~= "table" then return nil, nil end
    local v = Value.read(d)
    if Value.empty(v) then return nil, d end
    return v, d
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
    local fid = integer(a.fixture, "The fixture ID", 0, 999999999)
    local index = attributeIndex(a.attribute)
    local sf = Fixture.find(ctx, fid)
    local f = Fixture.info(ctx, sf)
    local out = { fixture_id = fid, fixture_name = f.name, patch = f.patch, patch_index = sf, attribute = a.attribute, attribute_index = index }
    local ui, where
    for _, i in ipairs(sortedKeys(Fixture.family(ctx, { [sf] = true }))) do
        ui = channelOf(i, index)
        if ui then where = i break end
    end
    if not ui then fail("not_found", "Fixture " .. fid .. " has no attribute " .. a.attribute .. ".") end
    out.ui_channel_index = ui
    if where ~= sf then out.cell = Fixture.label(Fixture.info(ctx, where)) end
    local v, d = progRow(ui)
    out.in_programmer = v ~= nil
    if v then
        out.programmer = { active = v.active, preset = Preset.label(ctx, v.link, v.linkHandle), owner = Prog.owner(ui, v) }
        for i, s in ipairs(v.steps) do
            out.programmer["step" .. i] = { absolute = round(s.abs), absolute_value = d[i] and tonumber(d[i].absolute_value) or nil, relative = round(s.rel) }
        end
    end
    local levels = {}
    if outputOf(ctx, where, levels) or next(levels) then out.dmx_output_percent = levels[Channel.info(ctx, ui).attribute] end
    return out
end)

operation("fix.status", "read", "the query", function(ctx, a)
    local fid = integer(a.fixture, "The fixture ID", 0, 999999999)
    local sf = Fixture.find(ctx, fid)
    local f = Fixture.info(ctx, sf)
    local out = { fixture_id = fid, name = f.name, patch = f.patch, patch_index = sf, selected = false,
        in_programmer = false, programmer_values = {}, output_values = {} }
    for _, i in ipairs(Selection.list()) do if i == sf then out.selected = true end end
    local complete = true
    for _, i in ipairs(sortedKeys(Fixture.family(ctx, { [sf] = true }))) do
        local prefix = i ~= sf and (tostring(Fixture.info(ctx, i).cell or i) .. ".") or ""
        for _, ui in ipairs(Channel.list(ctx, i)) do
            local v = progRow(ui)
            if v then
                out.in_programmer = true
                out.programmer_values[prefix .. Channel.info(ctx, ui).attribute] = round(v.steps[1].abs or v.steps[1].rel)
            end
            ctx:work(2)
        end
        local levels = {}
        complete = outputOf(ctx, i, levels) and complete
        for name, level in pairs(levels) do out.output_values[prefix .. name] = level end
    end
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
                    out[#out + 1] = { sequence = seq.no, sequence_name = seq.name, cue = cueText(c.k), cue_name = Obj.name(c.h),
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
                delay_out = main.delay_out ~= 0 and main.delay_out or nil, command = main.command, release = props.release,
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
        if last and Obj.no(last) > 0 then out.last_cue, out.last_cue_name = cueText(math.floor(Obj.no(last) + 0.5)), Obj.name(last) end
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
            ctx:warn("Cue " .. cueText(book.notes.strange) .. " has a tracking distance that I cannot read, so I left out its values. They may track into this cue.")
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

-- One executor, or nil when nothing is on it.
local function executorAt(address)
    local h = Obj.list(address)[1]
    if h then return h end
    local ok, g = pcall(function() return GetObject(address) end)
    return ok and g or nil
end

local function assignedTo(exec)
    local ok, h = pcall(function() return exec:GetAssignedObj() end)
    return ok and h or nil
end

local function isRunning(h)
    local ok, v = pcall(function() return h:HasActivePlayback() end)
    return ok and v == true
end

operation("exec.list", "read", "the list", function(ctx, a)
    local page = integer(a.page, "The page", 1, 9999, 1)
    local h = executorAt("Page " .. page)
    if not h then fail("not_found", "Page " .. page .. " does not exist.") end
    local out = Json.array({})
    for _, e in ipairs(Obj.children(h)) do
        local row = { no = Obj.no(e), name = Obj.name(e) }
        local target = assignedTo(e)
        if target then
            row.assigned_name, row.assigned_class, row.assigned_no = Obj.name(target), Obj.class(target), Obj.no(target)
            row.is_running = isRunning(e) or isRunning(target)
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


-- ---- change log -------------------------------------------------------------

operation("log.read", "read", "the change log", function(ctx, a)
    local limit = integer(a.limit, "The limit", 1, 500, 20)
    local out = Json.array({})
    local all = Log.all(ctx)
    for i = 1, math.min(limit, #all) do out[i] = all[i] end
    return { changes = out, total = #all, file = Files.changes, showfile = Station.network("ShowFile") }
end)


-- ---- the live programmer ----------------------------------------------------

local LIVE = "These values are on stage now, because this uses the live programmer. Clear them with ma3_clear_programmer as soon as they are stored."
local TAKE_BACK = " Some of the values may be on stage already. ma3_clear_programmer takes them back; it works in every mode."

local function needNormal()
    local env = Preview.name()
    if env ~= nil and env ~= "Normal" then
        fail("in_preview", "This station is in " .. env .. ", so this would not go to the live programmer. Nothing was changed. "
            .. "Leave it first (ma3_recover after an interrupted edit, otherwise Preview Off at the console).")
    end
    Profile.check()
end

-- Patch indices as a set.
local function setOf(list)
    local set = {}
    for _, sf in ipairs(list) do set[sf] = true end
    return set
end

-- The programmer values of some fixtures.
local function rowsOfFixtures(ctx, set)
    local rows = {}
    for sf in pairs(set) do
        for _, ui in ipairs(Channel.list(ctx, sf)) do
            local v = progRow(ui)
            if v then rows[ui] = v end
            ctx:work(1)
        end
    end
    return rows
end

local function setAttribute(ctx, name, value)
    local level = string.format("%.4f", value):gsub(",", ".")
    ctx:cmd('Attribute "' .. name .. '" At Absolute Percent ' .. level)
end

operation("sel.get", "read", "the query", function(ctx)
    local list, out = Selection.list(), Json.array({})
    for i, sf in ipairs(list) do
        local f = Fixture.info(ctx, sf)
        out[i] = { fid = f.fid, cid = f.cid, name = f.name, patch_index = sf, cell_of = f.parentFid, cell = f.parentFid and f.cell or nil }
        ctx:work(3)
    end
    return { count = #list, fixtures = out, environment = Preview.name() }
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
    local rows = rowsOut(ctx, scan.rows, function(r, ui, v)
        r.active = v.active
        r.owner = Prog.owner(ui, v)
    end)
    return { rows = rows, active = scan.active, channels_scanned = scan.channels,
        selection_count = #Selection.list(), environment = Preview.name() }
end)

-- What the console says about the values it shows, without any interpretation. Only for the check
-- on a real console (ma3_mcp/test_endpoints.py), which has to find out how the values of another
-- user can be told from our own.
--   part: also try to read the programmer as an object. Nobody has tried this yet.
operation("prog.raw", "read", "the query", function(ctx, a)
    local function fields(t)
        local out = {}
        for key, v in pairs(type(t) == "table" and t or {}) do
            if type(key) == "string" and type(v) ~= "table" then out[key] = Obj.is(v) and (Obj.addr(v) or "handle") or v end
        end
        return out
    end
    local function list()
        local t = { count = 0, rows = Json.array({}) }
        function t.add(ui, d)
            t.count = t.count + 1
            if t.count > 100 then return end
            local c = Channel.info(ctx, ui)
            t.rows[t.count] = { channel = ui, fixture = c.fixture, attribute = c.attribute, value = fields(d), step = fields(d[1]) }
        end
        return t
    end
    local shown = list()
    for ui = 0, Channel.count() do
        local ok, d = pcall(GetProgPhaser, ui, false)
        if ok and type(d) == "table" and not Value.empty(Value.read(d)) then shown.add(ui, d) end
        ctx:work(1)
    end
    local out = { environment = Preview.name(), count = shown.count, rows = shown.rows }
    if a.part then
        local held = list()
        local ok, data = pcall(function() return GetPresetData(ProgrammerPart(), false, false) end)
        local channels = {}
        for ui, d in pairs(ok and type(data) == "table" and data or {}) do
            if type(ui) == "number" and type(d) == "table" then channels[ui] = d end
        end
        for _, ui in ipairs(sortedKeys(channels)) do
            held.add(ui, channels[ui])
            ctx:work(1)
        end
        out.part = { count = held.count, rows = held.rows, problem = not ok and tostring(data) or type(data) ~= "table" and "no table" or nil }
    end
    return out
end)

operation("prog.value", "read", "the query", function(ctx, a)
    local fid = integer(a.fixture, "The fixture ID", 0, 999999999)
    local index = attributeIndex(a.attribute)
    local sf = Fixture.find(ctx, fid)
    local known = false
    for _, i in ipairs(sortedKeys(Fixture.family(ctx, { [sf] = true }))) do
        local ui = channelOf(i, index)
        if ui then
            known = true
            local v = progRow(ui)
            if v then
                return { fixture = fid, attribute = a.attribute, in_programmer = true, value = round(v.steps[1].abs), relative = round(v.steps[1].rel),
                    active = v.active, preset = Preset.label(ctx, v.link, v.linkHandle), owner = Prog.owner(ui, v),
                    cell = i ~= sf and Fixture.label(Fixture.info(ctx, i)) or nil }
            end
        end
    end
    if not known then fail("not_found", "Fixture " .. fid .. " has no attribute " .. a.attribute .. ".") end
    return { fixture = fid, attribute = a.attribute, in_programmer = false }
end)

-- Works in every mode: an agent that was stopped can still take its values off the stage.
local function clearLive(ctx)
    ctx.summary = "Cleared the live programmer"
    needNormal()
    Prog.lease(ctx, true)
    ctx.cleaning = true
    -- What was set through this server and is there now. Stored values are on stage too.
    local mine, n = {}, 0
    for ui, v in pairs(G.ours or {}) do
        local shown = progRow(ui)
        if shown and Value.same(shown, v) then mine[ui], n = shown, n + 1 end
    end
    ctx:cmd("ClearAll", true)
    ctx:pause()
    local scan, other = Prog.scan(ctx), Station.problem()
    local left = 0
    for ui, v in pairs(mine) do
        if scan.rows[ui] and Value.identical(v, scan.rows[ui]) then left = left + 1 end
    end
    if n > 0 and left == n and not other then
        ctx:warn("MA3 said OK, but " .. (n == 1 and "the value that you set is" or "all " .. n .. " values that you set are") .. " still visible, exactly as before. "
            .. "Either nothing was cleared, or another user has the same on these fixtures. Look at the programmer at the console.")
        return { cleared = "unknown", still_visible = scan.count }
    end
    -- ClearAll empties the programmer of this user, so what is still visible is somebody else's.
    G.leftAfterClear, G.ours = not other and scan.rows or nil, {}
    G.lease.dirty = false
    if other then ctx:warn(other) end -- then these are the values of whoever logged in meanwhile
    return { cleared = true, still_visible = not other and scan.count or nil }
end
operation("prog.clear", "program", "clearing the programmer", clearLive, function() return true end)

-- Sets attributes on the selection of this user, on stage.
operation("prog.set", "program", "setting values", function(ctx, a)
    needNormal()
    local lease = Prog.lease(ctx)
    local wanted = {}
    for i, pair in ipairs(a.values or {}) do
        wanted[i] = { name = pair[1], index = attributeIndex(pair[1]), value = percent(pair[2], tostring(pair[1])) }
    end
    if #wanted == 0 then fail("bad_argument", "No values were given.") end
    local what = {}
    for i, w in ipairs(wanted) do what[i] = w.name .. " " .. plain(w.value) end
    ctx.summary = "Set " .. table.concat(what, ", ") .. " in the live programmer"
    if a.fixture ~= nil then
        local terms = Selection.parse("Fixture " .. integer(a.fixture, "The fixture ID", 0, 999999999))
        Selection.verify(terms)
        Selection.apply(ctx, terms)
    end
    local list = Selection.list()
    if #list == 0 then fail("nothing_selected", "No fixtures are selected. Call ma3_select first.") end

    lease.dirty, ctx.touched = true, true
    G.ours = G.ours or {}
    local here = Fixture.family(ctx, setOf(list))
    local before = rowsOfFixtures(ctx, here)
    local results, all, none, refused = Json.array({}), {}, {}, {}
    local onStage = false -- whether anything of this may be in the programmer by now
    local ok, err = pcall(function()
        for _, w in ipairs(wanted) do
            local set, failed = {}, {}
            local function count(sf, ui)
                local f, v = Fixture.info(ctx, sf), progRow(ui)
                local fixture = f.parentFid or f.fid or ("index " .. sf) -- the cells of a fixture count as one
                onStage = onStage or v ~= nil
                if v and #v.steps == 1 and Value.near(v.steps[1].abs, w.value) then
                    set[fixture], all[fixture], G.ours[ui] = true, true, v
                else
                    failed[fixture] = true
                end
            end
            for _, sf in ipairs(list) do
                local ui = channelOf(sf, w.index)
                if ui then
                    Station.check() -- this goes to the programmer of whoever is logged in here
                    pcall(function() SetProgPhaser(ui, { { absolute = w.value } }) end)
                    count(sf, ui)
                end
                ctx:work(3)
            end
            if next(set) == nil and next(failed) == nil then
                -- The attribute may be on the cells of the fixtures. The command line reaches those.
                local was = onStage
                onStage = true
                setAttribute(ctx, w.name, w.value)
                ctx:pause()
                onStage = was
                for sf in pairs(here) do
                    local ui = channelOf(sf, w.index)
                    if ui then count(sf, ui) end
                    ctx:work(3)
                end
            end
            if next(set) == nil then
                local list = next(failed) == nil and none or refused
                list[#list + 1] = w.name
            end
            results[#results + 1] = { attribute = w.name, value = w.value, fixtures_set = countKeys(set), not_confirmed = next(failed) and countKeys(failed) or nil }
        end
        -- The console adds values by itself, for example the other colors of a mix.
        for ui, v in pairs(rowsOfFixtures(ctx, here)) do
            if not before[ui] or not Value.identical(before[ui], v) then G.ours[ui] = v end
        end
        if #none > 0 then
            fail("nothing_applied", "None of the " .. #list .. " selected fixtures has " .. table.concat(none, ", ") .. ". ma3_list_attributes shows what a fixture has.",
                { results = results })
        end
        if #refused > 0 then
            fail("not_applied", "MA3 did not set " .. table.concat(refused, ", ") .. " to a fixed value on any of the " .. #list
                .. " selected fixtures. A phaser may be running on them. Clear the programmer and look at it at the console.", { results = results })
        end
    end)
    if not ok then
        if type(err) == "table" and onStage then err.message = err.message .. TAKE_BACK end
        error(err, 0)
    end
    ctx:warn(LIVE)
    return { results = results, fixtures_set = countKeys(all), selection_count = #list }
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

local function union(a, b)
    local out = {}
    for key in pairs(a) do out[key] = true end
    for key in pairs(b) do out[key] = true end
    return out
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
        for _, name in ipairs({ "name", "command", "tracking_distance" }) do out[n .. name] = p[name] or "" end
        for _, pair in ipairs(Cue.TIMES) do
            out[n .. pair[1]] = p[pair[1]] or (p.linked and p.linked[pair[1]]) or "None"
        end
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

-- The page of a cue from a snapshot, see Book.
local function pageOf(k, snap)
    if not snap then return nil end
    local flags = { release = snap.props.release ~= nil, breaks = snap.props["break"] ~= nil }
    for _, p in ipairs(snap.props.parts) do flags[p.part] = p.tracking_distance end
    return Book.page(k, snap.parts, flags)
end

-- One cue or part that is stored, from the live programmer or in Preview:
--   k, part, mode, cueOnly, name, timing, trigger: what was asked for
--   what, where: "Dimmer 50 on Group 1" and "cue 5 part 1", for messages
--   live:      it comes from the live programmer
--   snap:      the cue before, nil for a new one;  backup: the copy of it
--   known:     whether the client knows what was in the cue
--   follower:  with Cue Only the cue behind it: { k, snap, backup }, nil when there is none
--   joins:     the entry before it in the same request created the cue, and this is one more part for
--              it. Both are one change.   entry: its change log entry
--   expected:  what has to be in the cue, see Edit.verify;  others: the same
--   start:     what was visible in Preview before this request put anything in
--   removed:   channels that an overwrite takes out of the cue
--   edit:      what it does to the sequence, see Stage
-- commit adds
--   after, followerAfter: both cues as this edit left them;  entry: see above

-- What is known as soon as the values are.
local function setExpected(ctx, item, expected)
    item.expected, item.removed = expected, {}
    local rows, elsewhere, unknown = {}, {}, Book.unknown()
    for ui, e in pairs(expected) do rows[ui] = e.value or unknown end
    for _, p in ipairs(item.snap and item.mode == "overwrite" and item.snap.parts or {}) do
        for ui in pairs(p.rows) do
            if p.no ~= item.part then elsewhere[ui] = true elseif not expected[ui] then item.removed[ui] = true end
        end
    end
    for ui in pairs(elsewhere) do item.removed[ui] = nil end
    function item.edit(book, way)
        local after = Book.with(book, item.k, Book.stored(ctx, book, item.k, item.part, item.mode, rows))
        local behind = item.cueOnly and Book.after(book, item.k)
        if behind then after = Book.with(after, behind.k, Book.kept(ctx, book, behind, rows, way)) end
        return after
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

-- The channels of some parts, see Cue.values.
local function channelsOf(parts)
    local out = {}
    for _, p in ipairs(parts) do for ui in pairs(p.rows) do out[ui] = true end end
    return out
end

-- Cues with a tracking break behind cue k. When something in front of them changes, MA3 writes the
-- old values into them, so that they look as before. Returns { { k, snap }, ... }
local function breaksBehind(ctx, seq, book, k, channels)
    local out = {}
    for _, b in ipairs(Book.breaksBehind(ctx, book, k, channels)) do
        local h = Cue.find(seq, b)
        if h then out[#out + 1] = { k = b, snap = Cue.snapshot(ctx, h) } end
    end
    return out
end

-- For a dry run: tells about the cues with a tracking break that the edit reaches.
--   before, after: the sequence, see Book.apply;  edited: numbers of the cues that the edit is about, as a set
local function foreseeBreaks(ctx, before, after, edited)
    local reached = {}
    for _, page in ipairs(after.pages) do
        if page.breaks and not edited[page.k] and page ~= Book.find(before, page.k) then reached[#reached + 1] = cueText(page.k) end
    end
    if #reached > 0 then
        ctx:warn("There is a tracking break in " .. (#reached == 1 and "cue " or "cues ") .. table.concat(reached, ", ")
            .. ". MA3 should write the old values into it, so that nothing changes from there on. "
            .. "I cannot see whether the break has a filter; what it does not stop would change later cues as well.")
    end
end

-- For a dry run: which later cues would look different.
--   done: the edits of the same request that come first
local function foresee(ctx, seq, item, done)
    local before = Book.open(ctx, seq)
    local way = Book.ways(before)[1]
    for _, step in ipairs(done or {}) do before = Book.apply(ctx, before, step, way) end
    local after, behind = Book.apply(ctx, before, item, way), item.cueOnly and Book.after(before, item.k)
    if not behind then
        foreseeBreaks(ctx, before, after, { [item.k] = true })
        return Book.later(ctx, before, after, item.k)
    end
    local old, except, new, gone = Book.look(ctx, before, behind.k, union(item.expected, item.removed), way), {}, 0, 0
    for ui in pairs(item.expected) do if not old[ui] then except[ui], new = true, new + 1 end end
    for ui in pairs(item.removed) do if old[ui] and old[ui].k == item.k then except[ui], gone = true, gone + 1 end end
    if new > 0 then
        ctx:warn("Cue " .. cueText(behind.k) .. " has no value yet for " .. new .. " channels of " .. item.where .. ", so with cue_only MA3 would write default values for them into cue "
            .. cueText(behind.k) .. ".")
    end
    if gone > 0 then
        ctx:warn("The overwrite would take " .. gone .. " channels out of " .. item.where .. ". I do not know whether cue_only keeps their values for cue "
            .. cueText(behind.k) .. ". The result of the real edit tells.")
    end
    local later = Book.later(ctx, before, after, item.k, except)
    if later then
        ctx:warn("cue_only only keeps the next cue as it was. Others would look different, because of a tracking distance. See tracks_into.")
    end
    return later
end

-- The cue behind cue k with its content, nil at the end. Cue Only writes into it.
local function nextCue(ctx, seq, k)
    local c = Seq.following(seq, k)
    return c and { k = c.k, snap = Cue.snapshot(ctx, c.h) } or nil
end

-- What changed for the cues behind a cue that was stored with Cue Only, although it should keep
-- them as they are. The console only takes care of the next one.   before, after: see Book
local function checkCueOnly(ctx, item, before, after, out)
    local follower, channels, way = item.follower, union(item.expected, item.removed), Book.ways(before)[1]
    local old, now = Book.look(ctx, before, follower.k, channels, way), Book.look(ctx, after, follower.k, channels, way)
    local leaks, defaults, new = 0, 0, {}
    for ui in pairs(channels) do
        local a, b = old[ui], now[ui]
        if b and not a and b.k == follower.k then
            defaults, new[ui] = defaults + 1, true
        elseif not Book.same(a and a.v, b and b.v) then
            leaks = leaks + 1
        end
    end
    local changed = not item.followerAfter or item.followerAfter.print.values ~= follower.snap.print.values
    out.next_cue = { cue = cueText(follower.k), changed = changed, k = changed and follower.k or nil } -- with k the client forgets it
    if defaults > 0 then
        ctx:warn("Cue " .. cueText(follower.k) .. " had no value for " .. defaults .. " of these channels, so MA3 wrote default values for them into cue " .. cueText(follower.k) .. " (cue_only).")
    end
    out.tracks_into = Book.later(ctx, before, after, item.k, new)
    if leaks > 0 then
        ctx:warn("cue_only did not keep " .. leaks .. " values as they were for cue " .. cueText(follower.k)
            .. ". Check the cues in tracks_into, and undo this change if they do not look right.")
    elseif out.tracks_into then
        ctx:warn("cue_only only keeps the next cue as it was. Others look different now, because of a tracking distance. "
            .. "Check the cues in tracks_into, and undo this change if they do not look right.")
    end
end

-- What this edit left in a cue. Somebody else can change the cue in the same moment, right after
-- the store. That must not count as part of the edit: an undo would throw it away.
--   now, was:  snapshots of the cue
--   mine:      function(part number, channel): whether this edit can have changed it
--   fields:    the properties that this edit left, see fieldsOf; nil when that is not known
-- Returns now without the work of others, and whether there was any.
local function withoutOthers(ctx, now, was, mine, fields)
    local before, parts, others = {}, {}, false
    for _, p in ipairs(was and was.parts or {}) do before[p.no] = p end
    for i, p in ipairs(now.parts) do
        local old, rows = before[p.no] and before[p.no].rows or {}, {}
        before[p.no] = nil
        for ui, v in pairs(p.rows) do
            if mine(p.no, ui) or (old[ui] and Value.stored(old[ui], v)) then rows[ui] = v else rows[ui], others = old[ui], true end
        end
        for ui, v in pairs(old) do
            if not p.rows[ui] and not mine(p.no, ui) then rows[ui], others = v, true end
        end
        parts[i] = { no = p.no, rows = rows, own = p.own, readable = p.readable, count = countKeys(rows) }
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

-- What MA3 wrote into cues with a tracking break: { { cue, values, new, k }, ... }, nil for nothing.
--   new:    how many of the values are for channels that had no value there. Then nobody knows what it
--           writes, probably the default value
--   breaks: from breaksBehind. Each one gets "after", without what somebody else did there
--   book:   the sequence before the edit;  mine: see withoutOthers
local function keptByBreaks(ctx, seq, book, breaks, mine)
    local out = Json.array({})
    for _, b in ipairs(breaks) do
        local h = Cue.find(seq, b.k)
        b.after = h and withoutOthers(ctx, Cue.snapshot(ctx, h), b.snap, mine, fieldsOf(b.snap.props)) or nil
        local had, got = channelsOf(b.snap.parts), {}
        for ui in pairs(channelsOf(b.after and b.after.parts or {})) do if not had[ui] then got[ui] = true end end
        local n = countKeys(got)
        if n > 0 then
            local new = n - countKeys(Book.look(ctx, book, b.k, got))
            out[#out + 1] = { cue = cueText(b.k), values = n, new = new > 0 and new or nil, k = b.k }
            ctx:warn("Cue " .. cueText(b.k) .. " has a tracking break, so MA3 wrote " .. n .. " values into it to keep it as it was."
                .. (new > 0 and " It had no value for " .. new .. " of them before." or "") .. " ma3_undo_change does not take them out again.")
        end
    end
    return #out > 0 and out or nil
end

-- The properties that an edit left in a cue: see withoutOthers.
local function fieldsAfter(record)
    local out = fieldsOf(record.props)
    for key, v in pairs(record.left or {}) do out[key] = v end
    return out
end

-- Stores what is in the programmer to one cue or part, checks the result and writes the change
-- log. Used for the live programmer and inside Preview.
local function commit(ctx, seq, item, allowLive)
    local k, part, snap, follower = item.k, item.part, item.snap, item.follower
    local where = item.where .. " in sequence " .. seq.no
    local partExists = false
    for _, p in ipairs(snap and snap.parts or {}) do if p.no == part then partExists = true end end
    local mode = partExists and (item.mode or "merge") or nil
    local action = not snap and "create" or mode or "new part"

    local watched, before = { { k = k, snap = snap } }, Book.open(ctx, seq)
    if snap then before = Book.with(before, k, pageOf(k, snap)) end
    if item.cueOnly then watched.next = follower and follower.k or false end
    if follower then watched[2], before = follower, Book.with(before, follower.k, pageOf(follower.k, follower.snap)) end
    -- With Cue Only something new can start in the cue behind it.
    item.breaks = breaksBehind(ctx, seq, before, follower and follower.k or k, union(item.expected, item.removed))
    -- Time has passed since the cue was read.
    Stage.ready(ctx, seq, watched, function(quick) return storeEffect(ctx, seq, item, { quick = quick }) end, allowLive)

    local entry, target, nextTarget = item.entry, nil, nil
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
    if follower then
        -- With Cue Only the console also writes into the following cue.
        for _, t in ipairs(entry.targets) do if t.k == follower.k then nextTarget = t end end
        if not nextTarget then
            nextTarget = { k = follower.k, part = 0, action = "cue only", before = Cue.record(follower.snap), backup = follower.backup }
            table.insert(entry.targets, nextTarget)
        end
    end
    Log.begin(ctx, entry)
    local stored, verified, report, fields = false, nil, nil, nil
    local ok, err = pcall(function()
        -- Name the part when the cue has several; otherwise leave it to the console.
        local partNo = (part > 0 or (snap and #snap.parts > 1)) and part or nil
        if item.live then needNormal() end -- somebody can switch this station to Preview at any time
        Edit.store(ctx, seq, k, partNo, mode, item.cueOnly)
        stored = true
        ctx:pause()
        if not seq.h then seq.h = Seq.find(ctx, seq.no) end
        verified, report = Edit.verify(ctx, seq, k, part, item.expected, Cue.rowsOf(snap, part), mode, item.others or {})
        local behind = follower and Cue.find(seq, follower.k)
        item.followerAfter = behind and Cue.snapshot(ctx, behind) or nil
        local code, message = Edit.problem(report, where, countKeys(item.expected))
        if code then fail(code, message) end
        -- A store changes no properties. What a new cue or part starts with is up to the console.
        fields = snap and fieldsOf(snap.props) or { trigger_type = "Go", trigger_time = 0 }
        for key, v in pairs(fieldsOf(verified.props)) do if fields[key] == nil then fields[key] = v end end
        if item.name then fields[part .. " name"] = Edit.name(ctx, seq, k, part, item.name) or "" end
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
    local was, final, others = ctx.cleaning, nil, false
    -- Whether this edit can have changed a channel in one of the cues behind it.
    local function mine(_, ui)
        return item.expected[ui] ~= nil or item.removed[ui] ~= nil or (report ~= nil and report.foreign[ui] ~= nil)
    end
    ctx.cleaning = true
    pcall(function()
        local h = seq.h and Cue.find(seq, k)
        local raw = h and Cue.snapshot(ctx, h) or nil
        final = raw
        if raw and verified then
            local first = { props = raw.props, parts = verified.parts, count = verified.count, readable = verified.readable,
                print = { props = raw.print.props, values = verified.print.values } }
            -- What somebody put into the Preview programmer meanwhile was stored by this edit.
            local shown, rows = not item.live and next(report.foreign) and Prog.scan(ctx).rows or {}, Cue.rowsOf(verified, part)
            final, others = withoutOthers(ctx, first, snap, function(no, ui)
                if no ~= part then return item.expected[ui] ~= nil end -- MA3 takes a channel out of the other parts
                return not report.foreign[ui] or (shown[ui] ~= nil and item.start[ui] == nil and Value.same(shown[ui], rows[ui]))
            end, ok and fields or nil)
            others = others or raw.print.values ~= verified.print.values
        end
        if others then
            local what = namesOf(final.left or {})
            if final.print.values ~= raw.print.values then table.insert(what, 1, "values") end
            ctx:warn(OTHERS:format(where, table.concat(what, ", ")))
        end
        target.after, target.gone = Cue.record(final), not final or nil
        if nextTarget then
            if not item.followerAfter then
                local behind = Cue.find(seq, follower.k)
                item.followerAfter = behind and Cue.snapshot(ctx, behind) or nil
            end
            if item.followerAfter then
                item.followerAfter = withoutOthers(ctx, item.followerAfter, follower.snap, mine, fieldsOf(follower.snap.props))
            end
            nextTarget.after, nextTarget.gone = Cue.record(item.followerAfter), not item.followerAfter or nil
            if nextTarget.after and nextTarget.after.print.values == nextTarget.before.print.values then
                -- It was kept as it is by itself, so an undo has nothing to do there.
                for i, t in ipairs(entry.targets) do if t == nextTarget then table.remove(entry.targets, i) break end end
            end
        end
        item.kept = keptByBreaks(ctx, seq, before, item.breaks, mine)
        for _, kept in ipairs(item.kept or {}) do
            entry.kept_by_break = entry.kept_by_break or Json.array({})
            table.insert(entry.kept_by_break, kept)
        end
    end)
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
        kept_by_break = item.kept,
        -- Without a fingerprint the client has to read the cue before it can change it again.
        print = item.known and final and { props = not final.left and final.print.props or nil, values = final.print.values } or nil,
    }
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
    local after = Book.with(before, k, pageOf(k, final))
    for _, b in ipairs(item.breaks) do after = Book.with(after, b.k, pageOf(b.k, b.after)) end
    if follower then
        checkCueOnly(ctx, item, before, Book.with(after, follower.k, pageOf(follower.k, item.followerAfter)), out)
    else
        out.tracks_into = Book.later(ctx, before, after, k)
    end
    if not report.readable then
        ctx:warn("The console did not hand out the stored values of " .. where .. ", so they could not be checked. Look at the cue at the console.")
    elseif report.unsure > 0 then
        ctx:warn(report.unsure .. " values in " .. where .. " could not be checked, because another user has values on the same channels. Read the cue and compare.")
    end
    ctx.cleaning = was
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
    Edit.checkStorePreferences(ctx)

    local scan = Prog.scan(ctx)
    if scan.active == 0 then
        fail("programmer_empty", scan.count > 0
            and "Nothing was stored: the " .. scan.count .. " values in the programmer are not active any more, because they were stored already. MA3 would write an empty cue. Set the values again."
            or "Nothing was stored: the programmer is empty, so MA3 would write an empty cue.")
    end
    -- Values of other users can be visible here. The console does not store them, so only
    -- what was set through this server has to arrive in the cue.
    local expected, foreign, ours, stored = {}, 0, 0, 0
    for ui, v in pairs(scan.rows) do
        local owner = Prog.owner(ui, v)
        if not v.active then
            if owner == "ours" then stored = stored + 1 end
        elseif owner == "not ours" then
            foreign = foreign + 1
        else
            expected[ui] = { value = v, optional = owner ~= "ours" }
            if owner == "ours" then ours = ours + 1 end
        end
    end
    if next(expected) == nil then
        fail("programmer_empty", "Nothing was stored: the " .. foreign .. " values that are visible were still there after your last clear, so they belong to another user.")
    elseif ours == 0 and stored > 0 then
        fail("programmer_empty", "Nothing was stored: your " .. stored .. " values were stored already and are not active any more. The " .. countKeys(expected)
            .. " active values that are visible were not set through this server, so they may belong to another user. Set your values again.")
    end

    local h = Cue.find(seq, k)
    item.snap = h and Cue.snapshot(ctx, h) or nil
    if ours == 0 and item.mode == "overwrite" and item.snap and (item.snap.count > 0 or not item.snap.readable) then
        fail("programmer_empty", "Nothing was stored: none of the " .. countKeys(expected) .. " visible values was set through this server. If they belong to another user, MA3 stores nothing, "
            .. "and this overwrite would empty the cue. Set the values with ma3_set_attribute first, or use ma3_set_cue_values.")
    end
    setExpected(ctx, item, expected)
    local problem, known = Cue.guard(seq, k, item.snap, a.seen, a.override, "values", a.dry_run)
    item.known = known
    local effect = storeEffect(ctx, seq, item)
    local out = sequenceHead(seq)
    if a.dry_run then
        out.dry_run, out.cue, out.exists, out.values, out.removes = true, cueText(k), item.snap ~= nil, countKeys(expected), countKeys(item.removed)
        out.would_stop, out.live_effect = problem and problem.message or nil, effect
        out.tracks_into = foresee(ctx, seq, item)
        return out
    end
    if not a.allow_live then Stage.stopIfLive(effect) end

    ctx:openUndo("MCP: store cue " .. cueText(k))
    item.follower = item.cueOnly and nextCue(ctx, seq, k) or nil
    if a.backup ~= false then
        item.backup = Backup.copy(ctx, seq, k, item.snap)
        if item.follower then item.follower.backup = Backup.copy(ctx, seq, item.follower.k, item.follower.snap) end
    end
    local r = commit(ctx, seq, item, a.allow_live)
    for key, v in pairs(r) do out[key] = v end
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

-- Puts one look into the Preview programmer and adds to build what the cue has to hold:
--   build.family: fixtures used;  build.want[channel]: { value, link } as asked for
local function applyLook(ctx, pv, look, build)
    local list = Selection.apply(ctx, look.terms)
    if #list == 0 then fail("not_found", "\"" .. look.text .. "\" selects no fixtures.") end
    local here = Fixture.family(ctx, setOf(list))
    pv.touch(here)
    for sf in pairs(here) do build.family[sf] = true end
    -- A value of another user that was visible from the start can hide ours on that channel.
    local function hidden(ui, v) return pv.start[ui] ~= nil and Value.identical(pv.start[ui], v) end

    for _, p in ipairs(look.presets) do
        ctx:cmd("At Preset " .. p.ref)
        ctx:pause()
        local rows, attributes, unsure = rowsOfFixtures(ctx, here), {}, false
        for ui, v in pairs(rows) do
            if Value.follows(v, p.addr) then
                build.want[ui] = { link = p.addr }
                attributes[Channel.info(ctx, ui).attribute] = true
            end
        end
        local blind = next(attributes) == nil
        for ui, v in pairs(rows) do
            if not Value.follows(v, p.addr) and hidden(ui, v) then
                -- What the preset does to the other fixtures, it does to this one too. When all
                -- of it is hidden, the cue will show what it did.
                if attributes[Channel.info(ctx, ui).attribute] or (blind and not build.want[ui]) then
                    build.want[ui] = { link = p.addr, hidden = true }
                end
                unsure = true
            end
        end
        if blind and not unsure then
            fail("nothing_applied", "Preset " .. p.ref .. " (" .. tostring(p.name) .. ") has no values for " .. look.text .. ".")
        end
    end

    for _, w in ipairs(look.values) do setAttribute(ctx, w.name, w.value) end
    if #look.values > 0 then ctx:pause() end
    local rows = rowsOfFixtures(ctx, here)
    for _, w in ipairs(look.values) do
        local n = 0
        for ui, v in pairs(rows) do
            local c = Channel.info(ctx, ui)
            if lower(c.attribute) == lower(w.name) then
                n = n + 1
                local near = Value.near(v.steps[1].abs, w.value)
                if near and #v.steps == 1 then
                    build.want[ui] = {}
                elseif hidden(ui, v) then
                    build.want[ui] = { value = { steps = { { abs = w.value } } } }
                elseif near then
                    -- MA3 puts a value into the first step of a phaser that is there already.
                    fail("not_applied", w.name .. " of fixture " .. tostring(c.fixture) .. " would not be a fixed value but a phaser with " .. #v.steps
                        .. " steps, because a phaser is running on it or came with a preset of this look. Use a preset for " .. w.name .. " instead.")
                else
                    fail("not_applied", "MA3 set " .. w.name .. " of fixture " .. tostring(c.fixture) .. " to "
                        .. (v.steps[1].abs and plain(v.steps[1].abs) or "nothing") .. " instead of " .. plain(w.value) .. ".")
                end
            end
        end
        if n == 0 then fail("nothing_applied", "None of the fixtures in " .. look.text .. " has " .. w.name .. ".") end
    end

    for _, sf in ipairs(list) do
        local any = false
        for member in pairs(Fixture.family(ctx, { [sf] = true })) do
            for _, ui in ipairs(Channel.list(ctx, member)) do any = any or rows[ui] ~= nil end
        end
        if not any then table.insert(build.empty, Fixture.label(Fixture.info(ctx, sf))) end
    end
end

-- Everything that the store has to put into the cue, from what is in the programmer now.
local function expectedRows(ctx, pv, build)
    local expected = {}
    for ui, v in pairs(rowsOfFixtures(ctx, build.family)) do
        local want = build.want[ui]
        if want and want.hidden then
            expected[ui] = { link = want.link, optional = true }
        elseif want and want.value then
            expected[ui] = { value = want.value }
        elseif v.active and (want or not (pv.start[ui] and Value.identical(pv.start[ui], v))) then
            -- Also what the console added by itself, like the other colours of a mix.
            local link = want and want.link
            expected[ui] = { value = link and v or Value.unlinked(v), link = link }
        end
        pv.put(ui, v)
    end
    return expected
end

local function valuesOf(expected)
    local rows = {}
    for ui, e in pairs(expected) do if e.value and e.value.active ~= nil then rows[ui] = e.value end end
    return rows
end

-- Builds one cue in the Preview programmer and stores it. Returns what goes into the answer.
--   done: in a dry run, the edits of the same request that come before this one
local function programItem(ctx, pv, seq, item, a, done)
    local build = { family = {}, want = {}, empty = Json.array({}) }
    for _, look in ipairs(item.looks) do applyLook(ctx, pv, look, build) end
    local expected = expectedRows(ctx, pv, build)
    if next(expected) == nil then fail("nothing_applied", "There is nothing to store for " .. item.where .. ".") end
    setExpected(ctx, item, expected)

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
        local unseen = countKeys(item.expected) - countKeys(valuesOf(item.expected))
        if unseen > 0 then
            ctx:warn(unseen .. " values for " .. item.where .. " cannot be shown, because another user has values on the same channels.")
        end
    else
        item.start, item.others = pv.start, {}
        for ui, v in pairs(pv.start) do if build.family[Channel.info(ctx, ui).sf] then item.others[ui] = v end end
        r = commit(ctx, seq, item, a.allow_live)
    end
    if #build.empty > 0 then r.fixtures_without_values = build.empty end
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
    local function output()
        local levels = {}
        for _, universe in ipairs(type(a.universes) == "table" and a.universes or {}) do
            for address, level in pairs(GetDMXUniverse(universe, true)) do levels[universe .. "." .. address] = tonumber(level) end
        end
        return levels
    end
    -- Adds the addresses that are not as before to a set.
    local before = output()
    local function compare(set)
        local now = output()
        for address in pairs(union(before, now)) do
            if math.abs((now[address] or 0) - (before[address] or 0)) > 0.5 then set[address] = true end
        end
    end
    local function watch(set, seconds)
        for _ = 1, math.ceil(seconds / 0.1) do
            ctx:pause(0.1)
            compare(set)
        end
    end
    -- What moves by itself, for example in an effect, says nothing.
    local moving, inside, after, build = {}, {}, {}, { family = {}, want = {}, empty = {} }
    watch(moving, 1)
    Preview.run(ctx, "testing Preview", function(pv)
        applyLook(ctx, pv, look, build)
        expectedRows(ctx, pv, build)
        watch(inside, integer(a.seconds, "The time", 1, 10, 1))
    end)
    watch(after, 0.5)
    local function changed(set)
        local list = Json.array({})
        for _, address in ipairs(sortedKeys(set)) do if not moving[address] then list[#list + 1] = address end end
        return list
    end
    return { values = countKeys(build.want), moving = countKeys(moving), changed_inside = changed(inside), changed_after = changed(after) }
end)

-- Cuts the request into runs of Preview. Backups are made outside, before a run starts. So a cue
-- that would change for a second time, also by Cue Only or a tracking break, has to wait for the
-- next run. Only a part that joins the one before it needs no backup: undoing them deletes the cue.
local function inRuns(seq, items)
    local there, breaks = {}, {} -- the cues that exist by then, and those with a tracking break
    for _, c in ipairs(Seq.cues(seq)) do
        there[c.k] = true
        if Cue.flag(c.h, "Break") then breaks[#breaks + 1] = c.k end
    end
    local runs, run, changed = {}, nil, nil
    local new = nil -- number of the cue that the item before this one belongs to, if it was created here
    for _, item in ipairs(items) do
        local behind
        if item.cueOnly then
            for k in pairs(there) do if k > item.k and (not behind or k < behind) then behind = k end end
        end
        item.joins = new == item.k
        if not run or (changed[item.k] and not item.joins) or (behind and changed[behind]) then
            run, changed = {}, {}
            runs[#runs + 1] = run
        end
        run[#run + 1] = item
        if not item.joins then new = not there[item.k] and item.k or nil end
        changed[item.k], there[item.k] = true, true
        if behind then changed[behind] = true end
        for _, b in ipairs(breaks) do if b > item.k then changed[b] = true end end
    end
    return runs
end

-- Builds cues in Preview: nothing changes on stage and the live programmer stays as it is.
operation("cue.program", "program", "the edit", function(ctx, a)
    local seq = Seq.resolve(ctx, a.sequence, true)
    if type(a.items) ~= "table" or #a.items == 0 then fail("bad_argument", "No cues were given.") end
    Edit.checkStorePreferences(ctx)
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
            local function alsoChanged(k, after)
                known[k] = after
                -- The client only knows this cue when it has read it.
                for _, other in ipairs(items) do if after and other.k == k then after.known = other.known end end
            end
            if item.follower then alsoChanged(item.follower.k, item.followerAfter) end
            for _, b in ipairs(item.breaks) do alsoChanged(b.k, b.after) end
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
            if not a.dry_run then
                ctx.step = "making backups"
                for _, item in ipairs(run) do
                    item.snap = known[item.k] or item.snap
                    item.follower = item.cueOnly and nextCue(ctx, seq, item.k) or nil
                    if a.backup ~= false then
                        if not item.joins then item.backup = Backup.copy(ctx, seq, item.k, item.snap) end
                        if item.follower then item.follower.backup = Backup.copy(ctx, seq, item.follower.k, item.follower.snap) end
                    end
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
    local trigger = kind and Edit.triggerAfter(seq, k, a.trigger) or nil
    local function effect(quick)
        return Stage.effect(ctx, seq, { { k = k, touches = next(timing) ~= nil, trigger = trigger } }, { quick = quick })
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
    Stage.ready(ctx, seq, { { k = k, snap = snap, what = "props" } }, effect, a.allow_live)
    local target = { k = k, part = part, action = "properties", before = Cue.record(snap), read = known or nil }
    local entry = Log.begin(ctx, { kind = "cue", sequence = seq.no, targets = Json.array({ target }),
        summary = "Set " .. table.concat(what, ", ") .. " in sequence " .. seq.no .. " cue " .. cueText(k) .. (part > 0 and " part " .. part or "") })
    local fields = fieldsOf(snap.props)
    local ok, err = pcall(function()
        if name then fields[part .. " name"] = Edit.name(ctx, seq, k, part, name) or "" end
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
    out.k, out.change_id = k, entry.id
    out.name, out.trigger_type, out.trigger_time = final.props.name, final.props.trigger_type, final.props.trigger_time
    out.print = known and { props = others and "?" or final.print.props } or nil -- the client has not seen the values
    for _, p in ipairs(final.props.parts) do
        if p.part == part then for _, pair in ipairs(Cue.TIMES) do out[pair[1]] = p[pair[1]] end end
    end
    return out
end)

-- Runs a Copy or Delete that is meant for cue k only, and tells when MA3 changed cues behind it as
-- well: the next one, because these commands have no option against Cue Only, and those with a
-- tracking break.
--   book:  the sequence before this;  steps: what this does to cue k, see Stage
-- Returns the same as keptByBreaks, and the cues with a break as they are now: { { k, after }, ... }
local function watchBehind(ctx, seq, book, k, steps, run)
    -- When a Release comes or goes, these are more than the channels that the cue has itself.
    local channels, after = {}, book
    for _, step in ipairs(steps) do
        if step.edit then after = step.edit(after) end
        channels = union(channels, (Book.changed(ctx, book, after)))
    end
    local breaks, behind = breaksBehind(ctx, seq, book, k, channels), Seq.following(seq, k)
    if breaks[1] and behind and breaks[1].k == behind.k then behind = nil end
    local was = behind and Cue.valuesPrint(ctx, Cue.values(ctx, behind.h))
    run()
    local h = behind and Cue.find(seq, behind.k)
    if h and Cue.valuesPrint(ctx, Cue.values(ctx, h)) ~= was then
        ctx:warn("MA3 also changed the values of cue " .. cueText(behind.k) .. ". That happens when the store setting \"Cue Only\" is on for this user. "
            .. "ma3_undo_change does not take these values out again. Please check that cue.")
    end
    return keptByBreaks(ctx, seq, book, breaks, function(_, ui) return channels[ui] ~= nil end), breaks
end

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
    local steps, book = { withoutCue(k) }, Book.open(ctx, seq)
    local function effect(quick) return Stage.effect(ctx, seq, steps, { quick = quick }) end
    local after, out = Book.apply(ctx, book, steps[1], Book.ways(book)[1]), sequenceHead(seq)
    out.cue, out.name, out.values, out.tracks_into = cueText(k), snap.props.name, snap.count, Book.later(ctx, book, after, k)
    if a.dry_run then
        foreseeBreaks(ctx, book, after, { [k] = true })
        out.dry_run, out.would_stop, out.live_effect = true, problem and problem.message or nil, effect()
        return out
    end
    if not a.allow_live then Stage.stopIfLive(effect()) end

    ctx:openUndo("MCP: delete cue " .. cueText(k))
    local target = { k = k, part = 0, action = "delete", before = Cue.record(snap), read = known or nil }
    if a.backup ~= false then target.backup = Backup.copy(ctx, seq, k, snap, true) end
    local entry = { kind = "cue", sequence = seq.no, targets = Json.array({ target }),
        summary = "Deleted sequence " .. seq.no .. " cue " .. cueText(k) .. (snap.props.name and " (" .. snap.props.name .. ")" or "") }
    local begun = false
    local ok, result, breaks = pcall(watchBehind, ctx, seq, book, k, steps, function()
        Stage.ready(ctx, seq, { { k = k, snap = snap } }, effect, a.allow_live)
        Log.begin(ctx, entry)
        begun = true
        deleteCue(ctx, seq, k)
    end)
    if not begun then error(result, 0) end
    ctx.cleaning = true -- only the log and the answer are missing
    if Cue.find(seq, k) then target.after = target.before else target.gone = true end
    if ok then
        after = steps[1].edit(book)
        for _, b in ipairs(breaks) do after = Book.with(after, b.k, pageOf(b.k, b.after)) end
        if #breaks > 0 then out.tracks_into = Book.later(ctx, book, after, k) end
        out.kept_by_break, entry.kept_by_break = result, result
    end
    Log.close(ctx, entry, ok, result)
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

-- The parts of a backup as they were made, or nil when it is gone or somebody changed it.
local function backupParts(ctx, t)
    if not t.backup then return nil end
    local b = Seq.find(ctx, t.backup.sequence)
    local copy = b and Cue.find({ no = t.backup.sequence, h = b }, t.backup.cue)
    local parts = copy and Cue.values(ctx, copy)
    if parts and Cue.valuesPrint(ctx, parts) == (t.backup.print or t.before.print.values) then return parts end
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

-- What has to be done to one cue to undo a change. Nothing is changed here. Returns
--   k, snap:   the cue as it is now, nil when it does not exist
--   delete:    it did not exist before
--   source:    where the old values come from: "backup", "nothing" (there were none), or nil
--              when the values that are there are the old ones
--   old:       the parts it had, with their values
--   drop:      parts that it did not have before
--   wanted:    the properties that it should have afterwards, see fieldsOf. The others stay as they are
--   newer:     what somebody changed in the meantime, as a text, or nil
--   does:      the same in words;  problem: { code, message } why it must not be done
--   replan:    function(snap) that plans the step again, for a cue that looks like this by now
local function planUndo(ctx, seq, change, t, override, known)
    local h = not known and Cue.find(seq, t.k)
    local snap = known or (h and Cue.snapshot(ctx, h)) or nil
    local name = "cue " .. cueText(t.k)
    local step = { k = t.k, t = t, snap = snap, drop = {}, wanted = {}, does = Json.array({}), onlyProps = t.action == "properties" }
    function step.replan(now)
        local new = planUndo(ctx, seq, change, t, true, now)
        step.snap = now
        if new.problem then return end -- then it stays as it is
        for _, key in ipairs({ "old", "source", "drop", "does", "wanted" }) do step[key] = new[key] end
    end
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
            step.old = backupParts(ctx, t)
            if step.old then
                step.source = "backup"
                step.does[#step.does + 1] = (snap and "put the old values of " .. name .. " back" or "bring " .. name .. " back")
                    .. " from the backup (sequence " .. t.backup.sequence .. " cue " .. cueText(t.backup.cue) .. ")"
            elseif t.before.values == 0 and not t.before.unreadable then
                step.source, step.old = "nothing", {}
                step.does[#step.does + 1] = snap and "take all values out of " .. name .. ", which had none" or "create " .. name .. " again, without values"
            elseif t.backup then
                problem("no_backup", "The backup of " .. name .. " (sequence " .. t.backup.sequence .. " cue " .. cueText(t.backup.cue)
                    .. ") is gone or was changed, so the cue cannot be put back.")
            else
                problem("no_backup", "There is no backup of " .. name .. " from before this change, so it cannot be put back.")
            end
        end
        for _, no in ipairs(step.drop) do step.does[#step.does + 1] = "delete part " .. no .. " of " .. name end
    end

    -- A copy may come without its Release, for example, so everything is set again after it.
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

-- What is still to be done of a step, one command after the other, see Stage.
--   snap: the cue as it is now. The old values may be in it already.
local function undoSteps(step, snap)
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

    -- The cue as it looks after each command: page(parts, properties)
    local out = { first }
    local function page(parts, fields, perhaps)
        local flags = { release = (fields.release or "") ~= "", breaks = (fields["break"] or "") ~= "" }
        for _, p in ipairs(parts) do
            local distance = fields[p.no .. " tracking_distance"]
            flags[p.no] = distance ~= "" and distance or nil
        end
        local new = Book.page(k, parts, flags)
        out[#out + 1] = { k = k, perhaps = perhaps, edit = function(book) return Book.with(book, k, new) end }
    end
    local parts, drop = {}, setOf(step.drop)
    local kept, extra = {}, {}
    for _, p in ipairs(snap and snap.parts or {}) do table.insert(drop[p.no] and extra or kept, p) end
    local restores = step.source and not step.restored
    if restores then kept = step.old end
    for _, p in ipairs(kept) do parts[#parts + 1] = p end
    -- Also when the values stay the same: with another part they get another fade.
    if snap and (restores or #extra > 0) then first.touches = true end
    if #extra > 0 then
        -- The old values come first. The parts that were not there before may stay until they are deleted.
        for _, p in ipairs(extra) do parts[#parts + 1] = p end
        table.sort(parts, function(a, b) return a.no < b.no end)
        page(parts, now)
    end
    -- A copy may come without its Release and tracking distances. Then they are set after it.
    if restores then page(kept, {}, true) end
    if snap then page(kept, now) end
    page(kept, wanted)
    return out
end

-- With Cue Only two cues belong to one change: the edited one, and the one behind it with the
-- values that keep it as it was. Returns the steps in an order that ends as it should: MA3 can
-- write something into the other cue on the way, because that has a tracking break. And in which
-- no cue looks different in between from how it looks before and after.
local function inOrder(ctx, seq, steps)
    if #steps ~= 2 then return steps end
    local book = Book.open(ctx, seq)
    local way, at = Book.ways(book)[1], math.max(steps[1].k, steps[2].k)
    local function faults(first, second)
        local states, wanted, channels = { book }, book, {}
        for i, step in ipairs({ first, second }) do
            states[i + 1] = states[i]
            for _, s in ipairs(undoSteps(step, step.snap)) do
                if s.edit and not s.perhaps then
                    states[i + 1], wanted = Book.apply(ctx, states[i + 1], s, way), s.edit(wanted, way)
                end
            end
        end
        states[4] = wanted
        local looks, wrong, between = {}, 0, 0
        for i = 2, 4 do channels = union(channels, (Book.changed(ctx, states[i - 1], states[i]))) end
        for i, state in ipairs(states) do looks[i] = Book.look(ctx, state, at, channels, way) end
        for ui in pairs(channels) do
            local v = {}
            for i = 1, 4 do v[i] = looks[i][ui] and looks[i][ui].v end
            if not Book.same(v[3], v[4]) then wrong = wrong + 1 end
            if not Book.same(v[2], v[1]) and not Book.same(v[2], v[3]) then between = between + 1 end
        end
        return wrong, between
    end
    local wrong, between = faults(steps[1], steps[2])
    local otherWrong, otherBetween = faults(steps[2], steps[1])
    if otherWrong < wrong or (otherWrong == wrong and otherBetween < between) then return { steps[2], steps[1] } end
    return steps
end

-- Does one step of an undo. Returns the cue afterwards, nil when it is gone.
--   rest:    the steps that follow
--   kept:    what MA3 wrote into cues with a tracking break is added to this, see keptByBreaks
--   reached: these cues are noted here, as they were before the undo and as they are now:
--            { [k] = { was, now } }
local function doUndo(ctx, seq, step, rest, kept, reached, allowLive)
    local k, t, snap = step.k, step.t, step.snap
    local address = Cue.address(seq, k)
    local function look()
        local h = Cue.find(seq, k)
        snap = h and Cue.snapshot(ctx, h) or nil
        return snap
    end
    local function ready()
        local watched = { { k = k, snap = snap, what = step.onlyProps and "props" or nil } }
        for _, s in ipairs(rest) do watched[#watched + 1] = { k = s.k, snap = s.snap, what = s.onlyProps and "props" or nil } end
        Stage.ready(ctx, seq, watched, function(quick)
            local steps = undoSteps(step, snap)
            for _, s in ipairs(rest) do
                for _, more in ipairs(undoSteps(s, s.snap)) do steps[#steps + 1] = more end
            end
            return Stage.effect(ctx, seq, steps, { quick = quick })
        end, allowLive)
    end
    local function watched(run)
        local wrote, breaks = watchBehind(ctx, seq, Book.open(ctx, seq), k, undoSteps(step, snap), run)
        for _, b in ipairs(breaks) do
            reached[b.k] = reached[b.k] or { was = b.snap }
            reached[b.k].now = b.after
        end
        for _, w in ipairs(wrote or {}) do
            kept[#kept + 1] = w
            -- When the undo has something to do in that cue as well, it starts from here.
            for _, s in ipairs(rest) do
                for _, b in ipairs(breaks) do if s.k == w.k and b.k == w.k then s.replan(b.after) end end
            end
        end
    end
    if step.delete then
        watched(function()
            ready()
            deleteCue(ctx, seq, k)
        end)
        return nil
    end
    if #step.does == 0 then return snap end

    -- Runs one command that changes the cue, and returns the cue afterwards. Nobody else can do
    -- anything in the frame of the command. So a property that is different when I look at the cue
    -- was set by somebody else and stays, unless the console took a moment to copy it.
    --   source: the cue that is copied
    local theirs = {} -- the values that these properties would have after the undo
    local function fields(h) return h and fieldsOf(Cue.props(h)) or {} end
    local function change(command, source)
        local was, set = {}, {}
        watched(function()
            ready()
            command()
            was = fields(Cue.find(seq, k))
            ctx:pause()
        end)
        local now, copied = look() and fieldsOf(snap.props) or {}, fields(source)
        for key, v in pairs(was) do
            if now[key] ~= nil and not sameField(now[key], v) and not sameField(now[key], copied[key]) then set[key] = true end
        end
        if set.trigger_type or set.trigger_time then set.trigger_type, set.trigger_time = true, true end -- they belong together
        for key in pairs(set) do
            theirs[key], step.wanted[key] = theirs[key] or step.wanted[key] or was[key], now[key]
        end
        return snap
    end

    -- The old values come back before anything goes away, so that no fixture is without a value
    -- in between.
    if step.source == "backup" then
        local from = { no = t.backup.sequence, h = Seq.find(ctx, t.backup.sequence) }
        change(function()
            ctx:cmd("Copy " .. Cue.address(from, t.backup.cue) .. " At " .. address
                .. ' /CopyCueSource "Content"' .. (snap and ' /CopyCueDestination "Overwrite"' or "") .. " /NoConfirmation", true)
        end, Cue.find(from, t.backup.cue))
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
    if next(fieldNames(step.wanted, fieldsOf(snap.props))) ~= nil then
        ready()
        putFields(ctx, seq, k, step.wanted)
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
    return snap
end

-- The fingerprints for the client after an undo. When it had read the cue before the change, it
-- knows what came back. Otherwise it has to read the cue again.
local function knownAgain(ctx, change, step, after)
    local before = step.t.before
    if not after or not before or not step.t.read or change.by ~= ctx.clientId then return nil end
    local function same(what) return after.print[what] == before.print[what] and before.print[what] or "?" end
    return { props = same("props"), values = not step.onlyProps and same("values") or nil }
end

operation("change.undo", "program", "the undo", function(ctx, a)
    Preview.needClean()
    local change = Log.find(ctx, tostring(a.id or ""))
    if change.undone_by then fail("already_undone", "Change " .. change.id .. " was undone already, by change " .. change.undone_by .. ".") end
    if change.kind ~= "cue" or type(change.targets) ~= "table" then
        fail("cannot_undo", "Only changes to cues can be undone here. This one was: " .. tostring(change.summary) .. ".")
    end
    local seq = Seq.resolve(ctx, change.sequence)
    local steps, problem = {}, nil
    for i, t in ipairs(change.targets) do
        checkEditable(seq, t.k)
        steps[i] = planUndo(ctx, seq, change, t, a.override)
        problem = problem or steps[i].problem
        steps[i].place = i
    end
    if not problem then steps = inOrder(ctx, seq, steps) end
    local all, does, effect = {}, Json.array({}), nil
    for _, step in ipairs(steps) do
        for _, text in ipairs(step.does) do does[#does + 1] = text end
        for _, s in ipairs(not problem and undoSteps(step, step.snap) or {}) do all[#all + 1] = s end
    end
    if not problem then effect = Stage.effect(ctx, seq, all) end
    local out, before, first = sequenceHead(seq), Book.open(ctx, seq), math.huge
    out.summary, out.does = change.summary, does
    for _, s in ipairs(all) do first = math.min(first, s.k) end
    if a.dry_run then
        local after, way, edited = before, Book.ways(before)[1], {}
        for _, s in ipairs(all) do
            if not s.perhaps then after, edited[s.k] = Book.apply(ctx, after, s, way), true end
        end
        out.tracks_into = Book.later(ctx, before, after, first)
        foreseeBreaks(ctx, before, after, edited)
    end
    for _, b in ipairs(change.kept_by_break or {}) do
        ctx:warn("This change made MA3 write " .. math.floor(b.values) .. " values into cue " .. tostring(b.cue) .. ", because that has a tracking break. They stay there. "
            .. (b.new and "Before, it had no value for " .. math.floor(b.new) .. " of them, so look at that cue." or "That cue looks the same with and without them."))
    end
    if a.dry_run then
        out.dry_run, out.would_stop, out.live_effect = true, problem and problem.message or nil, effect
        return out
    end
    if problem then fail(problem.code, problem.message) end
    if not a.allow_live then Stage.stopIfLive(effect) end
    for _, step in ipairs(steps) do
        if step.source == "nothing" then
            -- This one needs Preview. Find out now whether that works, not when half of the undo is done.
            Preview.run(ctx, "preparing the undo", function() end)
            break
        end
    end

    -- The cues as they are now are kept too, so that the undo can be undone.
    ctx:openUndo("MCP: undo " .. change.id)
    local entry = { kind = "cue", undo_of = change.id, sequence = seq.no, targets = Json.array({}), summary = "Undid: " .. tostring(change.summary) }
    local targets = {}
    for _, step in ipairs(steps) do
        local target = { k = step.k, part = step.t.part, action = step.onlyProps and "properties" or "undo", before = Cue.record(step.snap) }
        if a.backup ~= false and not step.onlyProps and #step.does > 0 then
            local ok, copy = pcall(Backup.copy, ctx, seq, step.k, step.snap, true)
            if ok then
                target.backup = copy
            elseif step.newer or type(copy) ~= "table" or not (copy.code == "backup_failed" or copy.code == "preview_in_use") then
                error(copy, 0)
            else
                -- Only this server's own edit goes away, so this is no reason to refuse. What the message
                -- says after its first sentence is about an edit that stops there.
                local why = copy.code == "preview_in_use" and "There are values of somebody else in Preview." or copy.message:match("^(.-%.)%s") or copy.message
                ctx:warn("Cue " .. cueText(step.k) .. " was not copied before the undo, so the undo itself cannot be undone. " .. why)
            end
        end
        targets[step.place] = target
        step.target = target
    end
    for i, target in ipairs(targets) do entry.targets[i] = target end
    Log.begin(ctx, entry)
    local prints, kept, reached = Json.array({}), Json.array({}), {}
    for _, step in ipairs(steps) do reached[step.k] = { was = step.snap } end
    local ok, err = pcall(function()
        for i, step in ipairs(steps) do
            local rest = {}
            for j = i + 1, #steps do rest[#rest + 1] = steps[j] end
            local now = doUndo(ctx, seq, step, rest, kept, reached, a.allow_live)
            reached[step.k].now = now
            step.done, step.target.after, step.target.gone = true, Cue.record(now), not now or nil
            prints[#prints + 1] = { k = step.k, print = knownAgain(ctx, change, step, now) }
        end
    end)
    ctx.cleaning = true -- only the log and the answer are missing
    if ok then
        for k, cue in pairs(reached) do before = Book.with(before, k, pageOf(k, cue.was)) end
        local after = before
        for k, cue in pairs(reached) do after = Book.with(after, k, pageOf(k, cue.now)) end
        out.tracks_into = Book.later(ctx, before, after, first)
    else
        pcall(function()
            for _, step in ipairs(steps) do
                if not step.done then
                    local h = Cue.find(seq, step.k)
                    step.target.after, step.target.gone = h and Cue.record(Cue.snapshot(ctx, h)) or nil, not h or nil
                end
            end
        end)
        if type(err) == "table" and ctx.touched then
            err.message = err.message .. " The undo is not complete. Look at the cue. To go on, repeat it with override=True; to go back, undo change " .. entry.id .. "."
        end
    end
    entry.kept_by_break = #kept > 0 and kept or nil
    Log.close(ctx, entry, ok, err)
    out.undone, out.change_id, out.prints, out.kept_by_break = change.id, entry.id, prints, entry.kept_by_break
    return out
end)

operation("recover", "program", "the recovery", function(ctx) return Preview.recover(ctx) end)


-- ---- executors --------------------------------------------------------------

-- An executor has no name of its own. It shows the name of what is on it, and labeling the
-- executor renames that object, wherever it is used.
local function labelExecutor(ctx, address, name)
    local target = assignedTo(executorAt(address))
    local before = target and Obj.name(target)
    ctx:cmd("Label " .. address .. ' "' .. name .. '"', true)
    ctx:pause()
    local shown, now = Obj.name(executorAt(address)), target and Obj.name(target)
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
    local source = Obj.list(kind .. " " .. number)[1]
    if not source then fail("not_found", kind .. " " .. number .. " does not exist.") end

    local exec = executorAt(address)
    local old = exec and assignedTo(exec)
    local before = old and { class = Obj.class(old), no = Obj.no(old), name = Obj.name(old) } or nil
    local same = old and Obj.addr(old) == Obj.addr(source) or false
    if old and not same then
        if not a.override then
            fail("occupied", address .. " already holds " .. tostring(before.class) .. " \"" .. tostring(before.name)
                .. "\". Nothing was changed. Choose a free executor, or pass override=True to replace it.")
        end
        if isRunning(exec) or isRunning(old) then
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
        local now = executorAt(address)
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
    local exec = executorAt(address)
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
    local exec = executorAt(address)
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
    return { address = address, action = a.action, assigned = Obj.name(target), is_running = isRunning(exec) or isRunning(target) }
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

-- Why this line would open such a window and what to do about it, or nil.
local function asks(text)
    local low, start, quoted = lower(text) .. ";", 1, false
    for i = 1, #low do
        local c = low:sub(i, i)
        if c == '"' then quoted = not quoted end
        if (c == ";" and not quoted) or i == #low then
            local part = low:sub(start, i - 1):gsub('"[^"]*"', '""')
            start = i + 1
            local word, rest = part:match("^ *([a-z]+) *(.-) *$")
            local function is(name, short) return word and #word >= short and name:sub(1, #word) == word end
            -- MA3 takes /NoConfirmation for the new name here.
            if is("saveshow", 2) and rest ~= "" then
                return "Use SaveShow with nothing behind it. With a new name, and also with /NC, MA3 opens a window at the console and waits for somebody to answer it."
            end
            local answered = false
            for option in part:gmatch("/ *([a-z]+)") do
                answered = answered or option == "nc" or ("noconfirmation"):sub(1, #option) == option
            end
            for name, short in pairs(ASKS) do
                if not answered and is(name, short) then
                    return "Add /NC to the " .. name .. " command. Otherwise MA3 can open a window at the console and wait for somebody to answer it."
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
    if kind then
        needNormal()
        local lease = Prog.lease(ctx)
        local before = kind == "value" and Prog.scan(ctx)
        ctx.touched = kind == "value"
        ctx:cmd(text)
        if before then
            lease.dirty = true
            ctx:pause()
            G.ours = G.ours or {}
            for ui, v in pairs(Prog.difference(Prog.scan(ctx), before)) do G.ours[ui] = v end
            ctx:warn(LIVE)
        end
        return { command = text, answer = "OK" }
    end
    Mode.require("full", "\"" .. text .. "\"")
    -- Errors tell which command the person at the console can use. An agent must not run it itself.
    if lower(text):find("mcp_mode", 1, true) or lower(text):find("mcp_shared_profile", 1, true) then
        fail("locked", "What agents may do is up to the person at the console. Ask them. Nothing was run.")
    end
    local window = asks(text)
    if window then fail("bad_argument", window .. " Nothing was run.") end
    -- Nobody can tell which commands use the programmer, so this counts for all of them. The
    -- playback tools do not need it.
    Profile.check()
    ctx:cmd(text, true)
    ctx:warn("This was a raw command: it was not checked, backed up or written to the change log.")
    return { command = text, answer = "OK" }
end, function(a) return ownProgrammerCommand(tostring(a.command or "")) == "clearall" end)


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
        if #Obj.list("Macro " .. (first + i)) > 0 then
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
            local line = Obj.list(address .. ".1")[1]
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
    -- "full" is never taken over from the last time: it is saved with the show file.
    local stored = Mode.stored()
    if not stored or stored == "full" then Mode.set("program") end

    local user = Station.user()
    if user ~= G.user then G.lease, G.ours, G.leftAfterClear = nil, nil, nil end -- those were about another programmer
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
