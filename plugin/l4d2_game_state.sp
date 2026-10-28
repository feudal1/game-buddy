#pragma semicolon 1
#pragma newdecls required

#include <sourcemod>

/**
 * GameBuddyState —— 求生之路2 实时状态导出插件
 *
 * 把杀敌数、特感、女妖/坦克、倒地/复活、章节切换等事件与快照，
 * 每 2 秒写成 JSON：addons/sourcemod/data/game_buddy_state.json
 * 由仓库里的陪玩 App（game-buddy/app）轮询读取喂给 AI。
 *
 * 只在本地服（单人/本地服务器）加载；打官方匹配不加载，无 VAC 风险。
 */

#define TEAM_SURVIVOR 2
#define TEAM_INFECTED 3
#define EV_MAX 16

public Plugin myinfo =
{
    name        = "GameBuddyState",
    author      = "feudal",
    description = "Export live L4D2 state JSON for the game-buddy AI overlay",
    version     = "1.0.0",
    url         = ""
};

// ---- 一整晚（插件加载起）累计 ----
int g_tCommons;
int g_tSpecials;
int g_tHeadshots;
int g_tWitch;
int g_tTank;

// ---- 当前章节（round_start / OnMapStart 重置）----
int g_mCommons;
int g_mSpecials;

// ---- 每个幸存者 ----
int g_pCommons[MAXPLAYERS + 1];
int g_pSpecials[MAXPLAYERS + 1];
int g_pHeadshots[MAXPLAYERS + 1];

// ---- 事件环形缓冲（app 用 seq 去重）----
int  g_evSeq[EV_MAX];
int  g_evTime[EV_MAX];
char g_evName[EV_MAX][24];
char g_evArg[EV_MAX][48];
int  g_evHead;   // 下一个写入位置
int  g_seq;      // 全局事件序号

char g_map[64];
int  g_loadTime;

public void OnPluginStart()
{
    g_loadTime = GetTime();
    LoadTranslations("common.phrases"); // 保持惯例，无实际文案依赖

    HookEvent("infected_death",       Ev_InfectedDeath);
    HookEvent("player_death",         Ev_PlayerDeath);
    HookEvent("witch_killed",         Ev_WitchKilled);
    HookEvent("player_incapacitated", Ev_Incap);
    HookEvent("revive_success",       Ev_Revive);
    HookEvent("tank_spawn",           Ev_TankSpawn);
    HookEvent("round_start",          Ev_RoundStart);
    HookEvent("mission_lost",         Ev_MissionLost);
    HookEvent("finale_win",           Ev_FinaleWin);
    HookEvent("map_transition",       Ev_MapTransition);

    RegAdminCmd("sm_gbstate", Cmd_State, ADMFLAG_GENERIC, "打印 GameBuddy 当前导出计数");

    CreateTimer(2.0, Timer_WriteState, _, TIMER_REPEAT);
    WriteState(); // 插件一加载就有文件，app 立刻能感知
}

public void OnMapStart()
{
    GetCurrentMap(g_map, sizeof(g_map));
    g_mCommons  = 0;
    g_mSpecials = 0;
    PushEvent("map_start", g_map);
}

public void OnClientDisconnect(int client)
{
    if (client >= 1 && client <= MaxClients)
    {
        g_pCommons[client]  = 0;
        g_pSpecials[client] = 0;
        g_pHeadshots[client] = 0;
    }
}

// ---------------------------------------------------------------- 事件 ----

public void Ev_InfectedDeath(Event event, const char[] name, bool dontBroadcast)
{
    int attacker = GetClientOfUserId(event.GetInt("userid"));
    if (!IsSurvivor(attacker))
    {
        return;
    }

    g_tCommons++;
    g_mCommons++;
    g_pCommons[attacker]++;

    if (event.GetBool("headshot"))
    {
        g_tHeadshots++;
        g_pHeadshots[attacker]++;
    }

    // 里程碑：本章节每 100 普感提醒一次
    if (g_mCommons > 0 && g_mCommons % 100 == 0)
    {
        char arg[32];
        Format(arg, sizeof(arg), "%d", g_mCommons);
        PushEvent("milestone_commons", arg);
    }
}

public void Ev_PlayerDeath(Event event, const char[] name, bool dontBroadcast)
{
    int victim   = GetClientOfUserId(event.GetInt("userid"));
    int attacker = GetClientOfUserId(event.GetInt("attacker"));
    if (victim <= 0 || !IsClientInGame(victim))
    {
        return;
    }

    int team = GetClientTeam(victim);
    if (team == TEAM_INFECTED)
    {
        char cls[24];
        GetInfectedClassName(victim, cls, sizeof(cls));

        g_tSpecials++;
        g_mSpecials++;
        if (IsSurvivor(attacker))
        {
            g_pSpecials[attacker]++;
        }

        if (StrEqual(cls, "Tank"))
        {
            g_tTank++;
            PushEvent("tank_down", cls);
        }
        else
        {
            PushEvent("special_down", cls);
            // 里程碑：本章节每 10 特感提醒一次
            if (g_mSpecials > 0 && g_mSpecials % 10 == 0)
            {
                char arg[32];
                Format(arg, sizeof(arg), "%d", g_mSpecials);
                PushEvent("milestone_specials", arg);
            }
        }
    }
    else if (team == TEAM_SURVIVOR)
    {
        char nm[MAX_NAME_LENGTH];
        GetClientName(victim, nm, sizeof(nm));
        PushEvent("survivor_died", nm);
    }
}

public void Ev_WitchKilled(Event event, const char[] name, bool dontBroadcast)
{
    int killer = GetClientOfUserId(event.GetInt("userid"));
    if (!IsSurvivor(killer))
    {
        return;
    }

    g_tWitch++;
    PushEvent("witch_killed", event.GetBool("oneshot") ? "秒杀" : "");
}

public void Ev_Incap(Event event, const char[] name, bool dontBroadcast)
{
    int victim = GetClientOfUserId(event.GetInt("userid"));
    if (victim > 0 && IsClientInGame(victim) && GetClientTeam(victim) == TEAM_SURVIVOR)
    {
        char nm[MAX_NAME_LENGTH];
        GetClientName(victim, nm, sizeof(nm));
        PushEvent("incap", nm);
    }
}

public void Ev_Revive(Event event, const char[] name, bool dontBroadcast)
{
    int subject = GetClientOfUserId(event.GetInt("subject"));
    if (subject > 0 && IsClientInGame(subject) && GetClientTeam(subject) == TEAM_SURVIVOR)
    {
        char nm[MAX_NAME_LENGTH];
        GetClientName(subject, nm, sizeof(nm));
        PushEvent("revive", nm);
    }
}

public void Ev_TankSpawn(Event event, const char[] name, bool dontBroadcast)
{
    PushEvent("tank_spawn", "");
}

public void Ev_RoundStart(Event event, const char[] name, bool dontBroadcast)
{
    g_mCommons  = 0;
    g_mSpecials = 0;
    PushEvent("round_start", g_map);
}

public void Ev_MissionLost(Event event, const char[] name, bool dontBroadcast)
{
    PushEvent("mission_lost", "");
}

public void Ev_FinaleWin(Event event, const char[] name, bool dontBroadcast)
{
    PushEvent("finale_win", "");
}

public void Ev_MapTransition(Event event, const char[] name, bool dontBroadcast)
{
    PushEvent("chapter_done", g_map);
}

// ---------------------------------------------------------------- 写盘 ----

public Action Timer_WriteState(Handle timer)
{
    WriteState();
    return Plugin_Continue;
}

void WriteState()
{
    char buf[4096];
    int now = GetTime();

    // 事件数组（时间正序：从最旧一条开始）
    char events[1200];
    events[0] = '\0';
    int written = 0;
    for (int i = EV_MAX; i >= 1; i--)
    {
        int idx = (g_evHead - i + EV_MAX * 4) % EV_MAX; // g_evHead 往前 EV_MAX 条
        if (g_evSeq[idx] == 0)
        {
            continue;
        }
        Format(events, sizeof(events), "%s%s{\"s\":%d,\"t\":%d,\"e\":\"%s\",\"a\":\"%s\"}",
               events,
               written > 0 ? "," : "",
               g_evSeq[idx], g_evTime[idx], g_evName[idx], g_evArg[idx]);
        written++;
    }

    // 幸存者列表
    char players[1600];
    players[0] = '\0';
    int counted = 0;
    for (int c = 1; c <= MaxClients; c++)
    {
        if (!IsClientInGame(c) || GetClientTeam(c) != TEAM_SURVIVOR)
        {
            continue;
        }

        char nm[MAX_NAME_LENGTH];
        char nmSafe[MAX_NAME_LENGTH];
        GetClientName(c, nm, sizeof(nm));
        JsonStrip(nm, nmSafe, sizeof(nmSafe));

        int hp = IsPlayerAlive(c) ? GetClientHealth(c) : 0;
        bool incap = false;
        if (IsPlayerAlive(c))
        {
            incap = view_as<bool>(GetEntProp(c, Prop_Send, "m_isIncapacitated"));
        }

        Format(players, sizeof(players), "%s%s{\"n\":\"%s\",\"bot\":%s,\"hp\":%d,\"incap\":%s,\"c\":%d,\"sp\":%d,\"hs\":%d}",
               players,
               counted > 0 ? "," : "",
               nmSafe,
               IsFakeClient(c) ? "true" : "false",
               hp,
               incap ? "true" : "false",
               g_pCommons[c], g_pSpecials[c], g_pHeadshots[c]);
        counted++;
    }

    char mapSafe[64];
    JsonStrip(g_map, mapSafe, sizeof(mapSafe));

    Format(buf, sizeof(buf), "%s{\"v\":1,\"game\":\"l4d2\",\"ts\":%d,\"uptime\":%d,\"map\":\"%s\",\"totals\":{\"commons\":%d,\"specials\":%d,\"headshots\":%d,\"witch\":%d,\"tank\":%d},\"map_totals\":{\"commons\":%d,\"specials\":%d},\"players\":[%s],\"events\":[%s],\"seq\":%d}", buf, now, now - g_loadTime, mapSafe, g_tCommons, g_tSpecials, g_tHeadshots, g_tWitch, g_tTank, g_mCommons, g_mSpecials, players, events, g_seq);

    File f = OpenFile("game_buddy_state.json", "w");
    if (f == null)
    {
        LogError("[GameBuddy] 无法写状态文件 addons/sourcemod/data/game_buddy_state.json");
        return;
    }
    f.WriteLine("%s", buf);
    delete f;
}

// ---------------------------------------------------------------- 工具 ----

bool IsSurvivor(int client)
{
    return client > 0 && client <= MaxClients && IsClientInGame(client)
        && GetClientTeam(client) == TEAM_SURVIVOR;
}

void GetInfectedClassName(int client, char[] out, int maxlen)
{
    int cls = GetEntProp(client, Prop_Send, "m_zombieClass");
    switch (cls)
    {
        case 1: strcopy(out, maxlen, "Smoker");
        case 2: strcopy(out, maxlen, "Boomer");
        case 3: strcopy(out, maxlen, "Hunter");
        case 4: strcopy(out, maxlen, "Spitter");
        case 5: strcopy(out, maxlen, "Jockey");
        case 6: strcopy(out, maxlen, "Charger");
        case 8: strcopy(out, maxlen, "Tank");
        default: strcopy(out, maxlen, "Infected");
    }
}

void PushEvent(const char[] e, const char[] arg)
{
    g_seq++;
    int idx = g_evHead % EV_MAX;
    g_evHead++;
    g_evSeq[idx]  = g_seq;
    g_evTime[idx] = GetTime();
    strcopy(g_evName[idx], 24, e);
    char argSafe[48];
    JsonStrip(arg, argSafe, sizeof(argSafe));
    strcopy(g_evArg[idx], 48, argSafe);
    WriteState(); // 事件立即落盘，不等 2 秒定时器
}

/** 去掉会破坏 JSON 的字符（引号/反斜杠/控制符），中文 UTF-8 原样保留。 */
void JsonStrip(const char[] src, char[] out, int maxlen)
{
    int o = 0;
    for (int i = 0; src[i] != '\0' && o < maxlen - 1; i++)
    {
        int ch = src[i];
        if (ch == '"' || ch == '\\' || ch < 0x20)
        {
            continue;
        }
        out[o++] = ch;
    }
    out[o] = '\0';
}

public Action Cmd_State(int client, int args)
{
    ReplyToCommand(client,
        "[GameBuddy] map=%s totals: 普感%d 特感%d 爆头%d 女妖%d 坦克%d | 本章节 普感%d 特感%d | seq=%d",
        g_map, g_tCommons, g_tSpecials, g_tHeadshots, g_tWitch, g_tTank,
        g_mCommons, g_mSpecials, g_seq);
    return Plugin_Handled;
}
