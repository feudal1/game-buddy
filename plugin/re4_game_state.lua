-- game-buddy 陪玩数据源（生化危机4：重制版 / REFramework autorun）
-- 每秒把战况 JSON 写 re4_game_buddy_state.json。
-- 注意：REFramework 沙箱里 io.open 的相对路径实际落在 reframework\data\
-- （不是游戏根目录！），且 os.remove/os.rename 不可靠（改名静默失败），
-- 所以改名失败时退回直接写目标文件；
-- game-buddy 按 mtime 停更 >20s 判下线，事件带单调 seq 消费端去重。
-- 只读不改：本脚本不碰任何游戏数据（不写血量、不调 spawn）。

local OUT_PATH = "re4_game_buddy_state.json"
local OUT_TMP = OUT_PATH .. ".tmp"
local TICK_SEC = 1.0

local BOSS_HP = 10000        -- max_hp ≥ 此值按「强敌」报事件（普通村民 ~几百到几千）
local HURT_DROP_PCT = 0.15   -- 单次掉血 ≥ 15% max 报 player_hurt
local HEAL_PCT = 0.15        -- 单次回血 ≥ 15% max 报 player_heal
local LOW_HP_PCT = 30        -- 血量低于 30% 报一次 player_low，回到 50% 解除
local SURGE_GAP_SEC = 30     -- 敌人大群涌出的报事件节流

local seq = 0
local events = {}
local function push(ev, a)
    seq = seq + 1
    events[#events + 1] = { s = seq, t = math.floor(os.clock()), e = ev, a = tostring(a or "") }
    while #events > 80 do table.remove(events, 1) end
end

local function try(fn, ...)
    local ok, r = pcall(fn, ...)
    if ok then return r end
    return nil
end

-- 按候选方法名挨个试，第一个不报错且非 nil 的返回值生效（arg 可省）
local function call_any(obj, names, arg)
    if obj == nil then return nil end
    for _, n in ipairs(names) do
        local r
        if arg ~= nil then
            r = try(function() return obj:call(n, arg) end)
        else
            r = try(function() return obj:call(n) end)
        end
        if r ~= nil then return r end
    end
    return nil
end

local function short_type(ctx)
    return try(function()
        return (ctx:get_type_definition():get_full_name() or ""):gsub("^chainsaw%.", ""):gsub("Context$", "")
    end)
end

local function get_hp(ctx)
    local hp = call_any(ctx, { "get_HitPoint" })
    if not hp then return nil, nil end
    local cur = call_any(hp, { "get_CurrentHitPoint" })
    local max = call_any(hp, { "get_DefaultHitPoint", "get_MaxHitPoint" })
    return cur, max
end

-- 玩家 KindID → 中文名（来自 il2cpp 类型表；未收录就回退类型短名）
local KIND_CN = {
    [200000] = "里昂",
    [200010] = "艾达",
    [200011] = "克劳瑟",
    [200009] = "汉克",
    [200012] = "艾什莉",
    [200001] = "艾什莉",
}
local function ctx_name(ctx)
    local kind = call_any(ctx, { "get_KindID" })
    if kind and KIND_CN[kind] then return KIND_CN[kind], kind end
    return short_type(ctx) or "?", kind
end

-- ---------------------------------------------------------------- 采样 ----
local start_clock = os.clock()
local last_tick = 0.0
local last_hp, last_hp_max = nil, nil
local low_flag = false
local last_hurt_at = 0.0
local last_weapon = nil
local ammo_low_flag = false
local last_scene = nil
local seen_enemies = {}      -- tostring(ctx) → { hp=cur, boss=bool, name=short }
local kills = 0
local alive_prev = 0
local last_surge_at = 0.0
local first_tick = true

local function sample()
    local cm = try(sdk.get_managed_singleton, "chainsaw.CharacterManager")
    if not cm then return nil end

    local pctx = try(function() return cm:call("getPlayerContextRef") end)
    if not pctx then
        pctx = try(function()
            local l = cm:call("get_PlayerContextList")
            if l and (l:call("get_Count") or 0) > 0 then return l:call("get_Item", 0) end
            return nil
        end)
    end
    if not pctx then return nil end

    local hp, hmax = get_hp(pctx)
    if not hp then return nil end
    hmax = hmax or 0
    local pname, pkind = ctx_name(pctx)

    -- 同伴（艾什莉等在列表 index 1）
    local partner = nil
    try(function()
        local l = cm:call("get_PlayerAndPartnerContextList")
        if l and (l:call("get_Count") or 0) > 1 then
            local actx = l:call("get_Item", 1)
            local ahp, amax = get_hp(actx)
            if ahp then
                local aname = ctx_name(actx)
                partner = { name = aname, hp = ahp, max = amax or 0 }
            end
        end
    end)

    -- 敌人列表
    local enemies = {}
    local alive_now = 0
    local elist = try(function() return cm:call("get_EnemyContextList") end)
    if elist then
        local n = try(function() return elist:call("get_Count") end) or 0
        for i = 0, n - 1 do
            local ectx = try(function() return elist:call("get_Item", i) end)
            if ectx then
                local ehp, emax = get_hp(ectx)
                if ehp ~= nil then
                    local key = tostring(ectx)
                    local st = short_type(ectx) or "?"
                    local boss = (emax or 0) >= BOSS_HP
                    if not first_tick then
                        local prev = seen_enemies[key]
                        if prev == nil and ehp > 0 then
                            if boss then push("boss_engage", st) end
                        elseif prev ~= nil and prev.hp > 0 and ehp <= 0 then
                            kills = kills + 1
                            if boss then push("boss_down", st) end
                            if kills % 10 == 0 then push("kill_milestone", kills) end
                        end
                    end
                    seen_enemies[key] = { hp = ehp, boss = boss, name = st }
                    if ehp > 0 then
                        alive_now = alive_now + 1
                        if #enemies < 12 then
                            enemies[#enemies + 1] = {
                                name = st,
                                kind = call_any(ectx, { "get_KindID" }),
                                hp = ehp, max = emax or 0, boss = boss,
                            }
                        end
                    end
                end
            end
        end
    end
    if first_tick then
        first_tick = false  -- 首轮只登记敌人不报事件
    elseif alive_now - alive_prev >= 4 and os.clock() - last_surge_at > SURGE_GAP_SEC then
        last_surge_at = os.clock()
        push("mob_surge", alive_now)
    end
    alive_prev = alive_now

    -- 玩家血量差分
    if last_hp ~= nil and hmax > 0 then
        if hp <= 0 and last_hp > 0 then
            push("player_dead", pname)
        else
            local drop = (last_hp - hp) / hmax
            local rise = (hp - last_hp) / hmax
            if drop >= HURT_DROP_PCT and os.clock() - last_hurt_at > 5 then
                last_hurt_at = os.clock()
                push("player_hurt", math.floor(hp / hmax * 100))
            elseif rise >= HEAL_PCT then
                push("player_heal", math.floor(hp / hmax * 100))
            end
            local pct = hp / hmax * 100
            if pct <= LOW_HP_PCT and not low_flag then
                low_flag = true
                push("player_low", math.floor(pct))
            elseif pct > 50 then
                low_flag = false
            end
        end
    end
    last_hp, last_hp_max = hp, hmax

    -- 钱（比塞塔）
    local money = nil
    local inv = try(sdk.get_managed_singleton, "chainsaw.InventoryManager")
    if inv then money = call_any(inv, { "get_CurrPTAS", "get_Ptas" }) end

    -- 当前武器
    local weapon = nil
    local eq = try(sdk.get_managed_singleton, "chainsaw.EquipmentManager")
    if eq then
        local w = call_any(eq, { "get_EquipWeapon", "get_EquippedWeapon" }, 0)
        if w then
            local wname = call_any(w, { "get_Name", "get_ItemName" })
            local wid = call_any(w, { "get_ItemID" })
            local ammo = call_any(w, { "get_CurrentAmmoCount", "get_AmmoCount", "get_CurrentBulletCount" })
            local amax = call_any(w, { "get_CurrentAmmoMax", "get_AmmoMax", "get_MaxBulletCount" })
            if not wname then wname = wid and string.format("0x%X", wid) or "武器" end
            weapon = { name = wname, ammo = ammo, cap = amax }
            local wkey = tostring(wid or wname)
            if last_weapon ~= nil and wkey ~= last_weapon then
                push("weapon_change", wname)
            end
            last_weapon = wkey
            local low = ammo and amax and amax > 0 and ammo > 0 and ammo / amax <= 0.2
            if low and not ammo_low_flag then
                push("ammo_low", wname)
            end
            ammo_low_flag = low and true or false
        end
    end

    -- 场景名（原生 SceneManager）
    local scene = nil
    try(function()
        local smgr = sdk.get_native_singleton("via.SceneManager")
        local stype = sdk.find_type_definition("via.SceneManager")
        local sc = sdk.call_native_func(smgr, stype, "get_CurrentScene")
        if sc then scene = sc:call("get_Name") end
    end)
    if scene and last_scene ~= nil and scene ~= last_scene then
        push("scene_change", scene)
    end
    if scene then last_scene = scene end

    return {
        v = 1, game = "re4",
        ts = os.time(), uptime = math.floor(os.clock() - start_clock),
        player = { name = pname, kind = pkind, hp = hp, max = hmax, dead = hp <= 0 },
        partner = partner,
        money = money,
        weapon = weapon,
        scene = scene,
        enemies = enemies,
        enemies_alive = alive_now,
        kills = kills,
        events = events,
        seq = seq,
    }
end

local function write_state(state)
    local body = try(function() return json.dump_string(state) end)
    if not body then return end
    local f = io.open(OUT_TMP, "wb")
    if f then f:write(body); f:close() end
    -- 沙箱里 os.remove/os.rename 可能不存在或静默失败（2026-11-16 实测：
    -- 只剩 .tmp、目标文件从未出现）。能原子改名最好，不行就把同一份 body
    -- 直写目标文件——文件几百字节、每秒重写，偶发读到半个 JSON 下一秒就好。
    local moved = try(function()
        if os.remove then os.remove(OUT_PATH) end
        if os.rename then return os.rename(OUT_TMP, OUT_PATH) end
        return nil
    end)
    if not moved then
        local g = io.open(OUT_PATH, "wb")
        if g then g:write(body); g:close() end
    end
end

re.on_frame(function()
    local now = os.clock()
    if now - last_tick < TICK_SEC then return end
    last_tick = now
    local state = try(sample)
    if state then write_state(state) end
end)

log.info("[game-buddy] RE4 状态探针已启动 → reframework\\data\\" .. OUT_PATH)
