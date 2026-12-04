--[[
PalMapSync - đồng bộ điểm dịch chuyển cho cả đội trong cùng một world.

Chạy trên máy HOST (người tạo phòng) hoặc dedicated server; người vào phòng không cần cài.
Cứ vài giây mod đọc danh sách điểm dịch chuyển đã mở (RecordData.FastTravelPointUnlockFlag)
của từng người chơi đang online:
  - Ai vừa mở điểm mới: mọi người khác được mở điểm đó, và nhận EXP bằng lượng EXP
    người mở vừa nhận (đo chênh lệch EXP của người mở, nhân exp_multiplier).
  - Boss, vùng đã khám phá... không bị đụng tới.
Mọi thao tác đều bọc pcall; lỗi chỉ ghi log, không làm văng game.

Nhật ký chẩn đoán: diag.jsonl (mỗi dòng một sự kiện JSON) cạnh thư mục Scripts. PalTool đọc file
này và gửi lên dữ liệu chung (bảng mod_events) để kiểm chứng những điều chưa xác minh:
cách đọc/ghi nào chạy được, EXP có lên cấp không, điểm được cấp có bị game ghi đè hay mất khi lưu không.
]]

local VERSION = "0.2.0"
local TAG = "[PalMapSync] "

local okCfg, CFG = pcall(require, "config")
if not okCfg or type(CFG) ~= "table" then CFG = {} end
local function opt(k, d) if CFG[k] == nil then return d end return CFG[k] end
local INTERVAL = opt("interval_ms", 2000)
local SHARE_EXP = opt("share_exp", true)
local EXP_MULT = opt("exp_multiplier", 1.0)
local EXP_CAP = opt("max_exp_per_point", 50000)
local CATCH_UP = opt("catch_up", true)
local DEBUG = opt("debug", true)
local DIAG = opt("diag", true)

local function log(msg) print(TAG .. msg .. "\n") end
local function dbg(msg) if DEBUG then log(msg) end end

-- --------------------------------------------------------------- nhật ký chẩn đoán (diag.jsonl)

local SCRIPT_DIR = (debug.getinfo(1, "S").source or ""):match("^@(.*[\\/])") or ""
local MOD_DIR = SCRIPT_DIR:gsub("[Ss]cripts[\\/]$", "")
local DIAG_FILE = MOD_DIR .. "diag.jsonl"
local GRANTED_FILE = MOD_DIR .. "granted.txt"
local DIAG_MAX = 2 * 1024 * 1024   -- quá cỡ này thì chỉ ghi lỗi, tránh đầy ổ đĩa
-- Mã phiên phải khác nhau giữa mọi máy, kể cả khi mở game cùng một giây: trộn thêm địa chỉ bộ nhớ
-- (khác nhau giữa các tiến trình) và đồng hồ CPU vào hạt giống ngẫu nhiên.
math.randomseed(os.time() ~ (tonumber(tostring({}):match("0x(%x+)") or tostring({}):match("(%x+)$") or "0", 16) or 0)
                ~ math.floor(os.clock() * 1000000))
local SESSION = string.format("%X%06X%06X", os.time(), math.random(0, 0xFFFFFF), math.random(0, 0xFFFFFF))
local seq = 0
local TICK = 0

local function json(v)
    local t = type(v)
    if t == "nil" then return "null"
    elseif t == "boolean" then return v and "true" or "false"
    elseif t == "number" then
        if v ~= v or v == math.huge or v == -math.huge then return "null" end
        if math.type(v) == "integer" then return tostring(v) end
        return string.format("%.6g", v)
    elseif t == "string" then
        return '"' .. v:gsub('[%c"\\]', function(c)
            local map = { ['"'] = '\\"', ['\\'] = '\\\\', ['\n'] = '\\n', ['\r'] = '\\r', ['\t'] = '\\t' }
            return map[c] or string.format("\\u%04x", c:byte())
        end) .. '"'
    elseif t == "table" then
        local n = #v
        if n > 0 or next(v) == nil then
            local parts = {}
            for i = 1, n do parts[i] = json(v[i]) end
            return "[" .. table.concat(parts, ",") .. "]"
        end
        local parts = {}
        for k, val in pairs(v) do parts[#parts + 1] = json(tostring(k)) .. ":" .. json(val) end
        table.sort(parts)
        return "{" .. table.concat(parts, ",") .. "}"
    end
    return json(tostring(v))
end

local function diag(kind, data)
    if not DIAG then return end
    pcall(function()
        local f = io.open(DIAG_FILE, "a")
        if not f then return end
        local size = f:seek("end")
        if size < DIAG_MAX or kind == "error" then
            seq = seq + 1
            f:write(json({ id = SESSION .. "-" .. seq, s = SESSION, k = kind, t = os.time(), v = VERSION,
                           tick = TICK, d = data or {} }), "\n")
        end
        f:close()
    end)
end

-- Điểm mod đã cấp ở các phiên trước, để kiểm tra có còn trong save không (sự kiện persist).
local previously_granted = {}
pcall(function()
    local f = io.open(GRANTED_FILE, "r")
    if not f then return end
    for line in f:lines() do
        local uid, key = line:match("^(%x+)\t(.+)$")
        if uid then
            previously_granted[uid] = previously_granted[uid] or {}
            previously_granted[uid][key] = true
        end
    end
    f:close()
end)

local function remember_grant(uid, key)
    pcall(function()
        local f = io.open(GRANTED_FILE, "a")
        if f then f:write(uid, "\t", key, "\n"); f:close() end
    end)
end

-- --------------------------------------------------------------- đọc dữ liệu người chơi

local function valid(o)
    if o == nil then return false end
    local ok, v = pcall(function() return o:IsValid() end)
    return ok and v
end

-- Thử lần lượt nhiều cách lấy một giá trị; trả về giá trị và tên cách chạy được (để ghi chẩn đoán).
local function try_paths(paths, accept)
    for _, p in ipairs(paths) do
        local ok, v = pcall(p[2])
        if ok and v ~= nil and (not accept or accept(v)) then return v, p[1] end
    end
    return nil, nil
end

local function uid_of(ps)
    local ok, s = pcall(function()
        local g = ps.PlayerUId
        return string.format("%08X%08X%08X%08X", g.A & 0xFFFFFFFF, g.B & 0xFFFFFFFF,
                                                g.C & 0xFFFFFFFF, g.D & 0xFFFFFFFF)
    end)
    return ok and s or nil
end

local function name_of(ps)
    return (try_paths({
        { "GetPlayerName", function() return ps:GetPlayerName():ToString() end },
        { "PlayerNamePrivate", function() return ps.PlayerNamePrivate:ToString() end },
    }, function(s) return s ~= "" end)) or "?"
end

local function record_of(ps)
    return try_paths({
        { "RecordData", function() return ps.RecordData end },
        { "GetRecordData", function() return ps:GetRecordData() end },
    }, valid)
end

local function ft_map(record)
    local ok, m = pcall(function() return record.FastTravelPointUnlockFlag end)
    if ok and m then return m end
    return nil
end

-- Tập điểm đã mở: { [tên điểm] = true }
local function read_points(map)
    local set, n = {}, 0
    local ok, err = pcall(function()
        map:ForEach(function(k, v)
            if v:get() then
                set[k:get():ToString()] = true
                n = n + 1
            end
        end)
    end)
    if not ok then return nil, tostring(err) end
    return set, n
end

local function individual_param(ps)
    return try_paths({
        { "CharacterParameterComponent:GetIndividualParameter",
          function() return ps.PawnPrivate.CharacterParameterComponent:GetIndividualParameter() end },
        { "CharacterParameterComponent.IndividualParameter",
          function() return ps.PawnPrivate.CharacterParameterComponent.IndividualParameter end },
    }, valid)
end

local function read_exp(ip)
    if not ip then return nil end
    local ok, e = pcall(function() return ip.SaveParameter.Exp end)
    if ok and type(e) == "number" then return e end
    return nil
end

local function read_level(ip)
    if not ip then return nil end
    return (try_paths({
        { "SaveParameter.Level", function() return ip.SaveParameter.Level end },
        { "GetLevel", function() return ip:GetLevel() end },
    }, function(v) return type(v) == "number" end))
end

-- Điểm công nghệ: chưa biết nằm ở đâu lúc chạy, thử vài chỗ và ghi lại chỗ nào đọc được.
local function read_tech(ps)
    return try_paths({
        { "ps.TechnologyPoint", function() return ps.TechnologyPoint end },
        { "ps.TechnologyData.TechnologyPoint", function() return ps.TechnologyData.TechnologyPoint end },
        { "ps:GetTechnologyData().TechnologyPoint", function() return ps:GetTechnologyData().TechnologyPoint end },
    }, function(v) return type(v) == "number" end)
end

-- --------------------------------------------------------------- ghi dữ liệu

local function add_point(map, key)
    local ok, err = pcall(function() map:Add(FName(key), true) end)
    return ok, err
end

-- Cộng EXP: thử hàm AddExp của game trước (có xử lý lên cấp); không được thì ghi thẳng vào SaveParameter.Exp.
local function add_exp(ip, amount)
    if not ip or amount <= 0 then return false, "no param", nil end
    local before = read_exp(ip)
    if before == nil then return false, "cannot read exp", nil end
    local okA, errA = pcall(function() ip:AddExp(amount) end)
    local after = read_exp(ip)
    if okA and after and after > before then return true, "AddExp", nil end
    local addexp_note = okA and "AddExp ran but exp unchanged" or ("AddExp error: " .. tostring(errA))
    local ok2, err = pcall(function() ip.SaveParameter.Exp = before + amount end)
    after = read_exp(ip)
    if ok2 and after and after >= before + amount then return true, "SaveParameter.Exp", addexp_note end
    return false, tostring(err), addexp_note
end

-- --------------------------------------------------------------- vòng đồng bộ

-- Trạng thái theo PlayerUId: known = điểm đã biết, exp/level/tech = lần đọc trước, granted = điểm do mod cấp.
local state = {}
local pending = {}   -- điểm mới chờ đo EXP ở lượt sau: { uid, keys = {..}, base = exp, ... }
local checks = {}    -- kiểm tra lại sau khi cấp: { due, uid, key, exp_after, level_after, delay }
local reported = {}  -- chỉ báo mỗi loại lỗi một lần

local function report_once(key, msg)
    if not reported[key] then
        reported[key] = true
        log(msg)
        diag("error", { key = key, msg = msg })
    end
end

local function collect()
    local list = {}
    local all = FindAllOf("PalPlayerState")
    if not all then return list end
    for _, ps in ipairs(all) do
        if valid(ps) then
            local uid = uid_of(ps)
            local rec, rec_via = nil, nil
            if uid then rec, rec_via = record_of(ps) end
            local map = rec and ft_map(rec)
            if not uid then
                report_once("uid", "Không đọc được PlayerUId của PalPlayerState.")
            elseif not rec then
                report_once("rec", "Không tìm thấy RecordData của người chơi " .. uid)
            elseif not map then
                report_once("map", "RecordData không có FastTravelPointUnlockFlag (game đổi cấu trúc?).")
            else
                local pts, n = read_points(map)
                if not pts then
                    report_once("read", "Không đọc được danh sách điểm dịch chuyển: " .. tostring(n))
                else
                    local ip, ip_via = individual_param(ps)
                    local tech, tech_via = read_tech(ps)
                    list[#list + 1] = { uid = uid, name = name_of(ps), map = map, pts = pts, n = n,
                                        ip = ip, exp = read_exp(ip), level = read_level(ip),
                                        tech = tech, ps = ps,
                                        via = { record = rec_via, param = ip_via, tech = tech_via } }
                end
            end
        end
    end
    return list
end

local function grant(target, key, exp_amount, from_name, from_uid)
    local ok, err = add_point(target.map, key)
    local ev = { target = target.uid, target_name = target.name, key = key, from = from_uid,
                 catch_up = from_uid == nil, add_ok = ok, add_err = (not ok) and tostring(err) or nil,
                 exp_before = target.exp, level_before = target.level }
    if not ok then
        report_once("add:" .. target.uid .. key,
                    string.format("Lỗi mở điểm %s cho %s: %s", key, target.name, tostring(err)))
        diag("grant", ev)
        return
    end
    target.pts[key] = true
    remember_grant(target.uid, key)
    local st = state[target.uid]
    if st then st.known[key] = true; st.granted[key] = true end
    local msg = string.format("Mở điểm %s cho %s (do %s mở)", key, target.name, from_name or "cả đội")
    if exp_amount and exp_amount > 0 then
        local okE, how, note = add_exp(target.ip, exp_amount)
        -- Cập nhật EXP gốc để lượt sau không tính nhầm EXP mod vừa cộng thành EXP mở điểm.
        target.exp = read_exp(target.ip) or target.exp
        target.level = read_level(target.ip) or target.level
        if st then st.got_exp = true end
        ev.exp_amount, ev.exp_ok, ev.exp_method, ev.addexp_note = exp_amount, okE, how, note
        msg = msg .. (okE and string.format(", +%d EXP (%s)", exp_amount, how)
                           or string.format(", KHÔNG cộng được EXP (%s)", tostring(how)))
    end
    ev.exp_after, ev.level_after = target.exp, target.level
    diag("grant", ev)
    for _, delay in ipairs({ 3, 30 }) do
        checks[#checks + 1] = { due = TICK + delay, uid = target.uid, key = key, delay = delay,
                                exp_after = target.exp, level_after = target.level }
    end
    log(msg)
end

local function run_checks(by_uid)
    for i = #checks, 1, -1 do
        local c = checks[i]
        if TICK >= c.due then
            table.remove(checks, i)
            local p = by_uid[c.uid]
            -- Người chơi đã thoát: không kiểm tra được, ghi lại để biết.
            diag("verify", { target = c.uid, key = c.key, delay_ticks = c.delay, online = p ~= nil,
                             present = p and (p.pts[c.key] == true) or nil,
                             exp_after_grant = c.exp_after, exp_now = p and p.exp,
                             level_after_grant = c.level_after, level_now = p and p.level })
        end
    end
end

local function tick()
    TICK = TICK + 1
    local players = collect()
    if #players == 0 then return end
    local by_uid = {}
    for _, p in ipairs(players) do by_uid[p.uid] = p end

    -- 1) Xử lý các điểm mới đã chờ một lượt để EXP kịp cộng cho người mở.
    for i = #pending, 1, -1 do
        local job = pending[i]
        local src = by_uid[job.uid]
        table.remove(pending, i)
        local per_point, delta = 0, nil
        if src and src.exp and job.base then
            delta = src.exp - job.base
            if SHARE_EXP and delta > 0 then
                per_point = math.floor(math.min(delta / #job.keys, EXP_CAP) * EXP_MULT)
            end
            dbg(string.format("%s mở %d điểm, EXP tăng %d -> chia mỗi điểm %d", job.name, #job.keys,
                              delta, per_point))
        end
        diag("unlock", { player = job.uid, name = job.name, keys = job.keys, exp_base = job.base,
                         exp_now = src and src.exp, exp_delta = delta, per_point = per_point,
                         level_before = job.level, level_now = src and src.level,
                         tech_before = job.tech, tech_now = src and src.tech,
                         online_others = #players - 1 })
        for _, key in ipairs(job.keys) do
            for _, p in ipairs(players) do
                if p.uid ~= job.uid and not p.pts[key] then
                    grant(p, key, per_point, job.name, job.uid)
                end
            end
        end
    end

    -- 2) Người mới xuất hiện: ghi nhận trạng thái và chẩn đoán cách đọc dữ liệu.
    for _, p in ipairs(players) do
        if not state[p.uid] then
            state[p.uid] = { known = {}, exp = p.exp, level = p.level, tech = p.tech, granted = {} }
            for k in pairs(p.pts) do state[p.uid].known[k] = true end
            log(string.format("Thấy người chơi %s (%s): %d điểm dịch chuyển, EXP %s", p.name, p.uid, p.n,
                              tostring(p.exp)))
            diag("probe", { player = p.uid, name = p.name, points = p.n, exp = p.exp, level = p.level,
                            tech = p.tech, via = p.via,
                            has_addexp = p.ip ~= nil and (try_paths({ { "AddExp",
                                function() return p.ip.AddExp end } }) ~= nil) })
            -- Điểm mod cấp ở phiên trước còn trong save không?
            local prev = previously_granted[p.uid]
            if prev then
                local total, present, missing = 0, 0, {}
                for k in pairs(prev) do
                    total = total + 1
                    if p.pts[k] then present = present + 1
                    elseif #missing < 20 then missing[#missing + 1] = k end
                end
                diag("persist", { player = p.uid, total = total, present = present, missing = missing })
                previously_granted[p.uid] = nil
            end
        end
    end
    -- Bù điểm (không kèm EXP) cho người còn thiếu: người vào sau, người vừa vào lại sau khi
    -- cả đội mở thêm điểm lúc họ offline. Chỉ tính điểm đã "known" (điểm vừa mở ở lượt này
    -- chưa có trong known nên sẽ được chia kèm EXP ở bước 1 lượt sau).
    if CATCH_UP then
        local union = {}
        for _, st in pairs(state) do for k in pairs(st.known) do union[k] = true end end
        for _, p in ipairs(players) do
            for k in pairs(union) do
                if not p.pts[k] and state[p.uid].known[k] == nil then grant(p, k, 0, nil, nil) end
            end
        end
    end

    -- 3) Phát hiện điểm người chơi vừa tự mở; theo dõi lên cấp của người được cộng EXP.
    for _, p in ipairs(players) do
        local st = state[p.uid]
        local new = {}
        for k in pairs(p.pts) do
            if not st.known[k] then new[#new + 1] = k; st.known[k] = true end
        end
        if #new > 0 then
            log(string.format("%s vừa mở %d điểm: %s", p.name, #new, table.concat(new, ", ")))
            pending[#pending + 1] = { uid = p.uid, name = p.name, keys = new, base = st.exp,
                                      level = st.level, tech = st.tech }
        end
        if st.got_exp and p.level and st.level and p.level ~= st.level then
            diag("level_change", { player = p.uid, from = st.level, to = p.level, exp = p.exp })
        end
        st.exp, st.level, st.tech = p.exp, p.level, p.tech
    end

    run_checks(by_uid)
end

-- --------------------------------------------------------------- khởi động

local function is_server()
    -- GameMode chỉ tồn tại trên máy chủ (host hoặc dedicated server).
    local gm = FindFirstOf("PalGameModeBase") or FindFirstOf("GameModeBase")
    return valid(gm)
end

log("Phiên bản " .. VERSION .. " đã nạp. Chu kỳ " .. INTERVAL .. " ms, chia EXP: " .. tostring(SHARE_EXP))
diag("start", { lua = _VERSION, mod_dir = MOD_DIR ~= "", config = { interval_ms = INTERVAL,
      share_exp = SHARE_EXP, exp_multiplier = EXP_MULT, max_exp_per_point = EXP_CAP, catch_up = CATCH_UP } })

local busy = false
local server_logged = false
LoopAsync(INTERVAL, function()
    if busy then return false end
    busy = true
    ExecuteInGameThread(function()
        local ok, err = pcall(function()
            if is_server() then
                if not server_logged then server_logged = true; diag("server", {}) end
                tick()
            end
        end)
        if not ok then report_once("tick:" .. tostring(err), "Lỗi: " .. tostring(err)) end
        busy = false
    end)
    return false
end)
