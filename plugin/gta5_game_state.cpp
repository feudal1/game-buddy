/*
	game-buddy GTA5 数据源（ScriptHookV .asi 插件）
	与 plugin/l4d2_game_state.sp 同构：把故事模式战况写成 JSON，
	由 app/watcher.py 轮询（mtime 新鲜度 + events.seq 去重）。

	写入: <游戏根目录>/game_buddy_state_gta5.json（临时文件 + 原子替换）
	节奏: 每 250ms tick 差分事件，1Hz 心跳写盘，事件立即写。
	安全: NETWORK_IS_SESSION_STARTED() 为真时不写（SHV 进线上会杀游戏，双保险）；
	      仅故事模式。native hash 已对照 alloc8or natives DB（2026-10）核验。

	构建（install_gta5.py 自动做）:
	  cl /LD /O2 /EHsc /utf-8 gta5_game_state.cpp ^
	     /I <shv_sdk>/inc /link /LIBPATH:<shv_sdk>/lib ScriptHookV.lib
	  产物改名为 gta5_game_state.asi
*/

#include <windows.h>
#include <cstdio>
#include <cstring>
#include <cstdint>
#include <ctime>

#include "main.h"
#include "types.h"
#include "nativeCaller.h"

// ---- natives（hash 均已对照 alloc8or/gta5-nativedb-data 核验）----
static Player N_PLAYER_ID() { return invoke<Player>(0x4F8644AF03D0E0D6); }
static Ped N_PLAYER_PED_ID() { return invoke<Ped>(0xD80958FC74E988A6); }
static BOOL N_IS_PLAYER_PLAYING(Player p) { return invoke<BOOL>(0x5E9564D8246B909A, p); }
static int N_GET_PLAYER_WANTED_LEVEL(Player p) { return invoke<int>(0xE28E54788CE8F12D, p); }
static BOOL N_IS_PLAYER_DEAD(Player p) { return invoke<BOOL>(0x424D4687FA1E5652, p); }
static BOOL N_IS_PLAYER_BEING_ARRESTED(Player p) { return invoke<BOOL>(0x388A47C51ABDAC8E, p, (BOOL)1); }
static BOOL N_DOES_ENTITY_EXIST(Entity e) { return invoke<BOOL>(0x7239B21A38F536BA, e); }
static int N_GET_ENTITY_HEALTH(Entity e) { return invoke<int>(0xEEF059FAD016D209, e); }
static int N_GET_PED_ARMOUR(Ped p) { return invoke<int>(0x9483AF821605B1D8, p); }
static Hash N_GET_ENTITY_MODEL(Entity e) { return invoke<Hash>(0x9F47B058362C84B5, e); }
static float N_GET_ENTITY_SPEED(Entity e) { return invoke<float>(0xD5037BA82E12416F, e); }
static Vector3 N_GET_ENTITY_COORDS(Entity e) { return invoke<Vector3>(0x3FEF770D40960D5A, e, (BOOL)0); }
static BOOL N_IS_PED_IN_ANY_VEHICLE(Ped p) { return invoke<BOOL>(0x997ABD671D25CA0B, p, (BOOL)0); }
static Vehicle N_GET_VEHICLE_PED_IS_IN(Ped p) { return invoke<Vehicle>(0x9A9112A0FE9A4713, p, (BOOL)0); }
static float N_GET_VEHICLE_BODY_HEALTH(Vehicle v) { return invoke<float>(0xF271147EB7B40F12, v); }
static const char *N_GET_DISPLAY_NAME_FROM_VEHICLE_MODEL(Hash m) { return invoke<const char *>(0xB215AAC32D25D019, m); }
static const char *N_GET_NAME_OF_ZONE(float x, float y, float z) { return invoke<const char *>(0xCD90657D4C30E1CA, x, y, z); }
static void N_GET_STREET_NAME_AT_COORD(float x, float y, float z, Hash *street, Hash *cross)
{
	invoke<Void>(0x2EB41072B4C1E4C0, x, y, z, street, cross);
}
static const char *N_GET_STREET_NAME_FROM_HASH_KEY(Hash h) { return invoke<const char *>(0xD0EF8A959B8A4CB9, h); }
static const char *N_GET_FILENAME_FOR_AUDIO_CONVERSATION(const char *label)
{
	return invoke<const char *>(0x7B5280EBA9840C72, label);
}
static BOOL N_STAT_GET_INT(Hash stat, int *out) { return invoke<BOOL>(0x767FBC2AC802EF3D, stat, out, -1); }
static Hash N_GET_HASH_KEY(const char *s) { return invoke<Hash>(0xD24D37CC275948CC, s); }
static BOOL N_NETWORK_IS_SESSION_STARTED() { return invoke<BOOL>(0x9DE624D2FC4B603F); }

// ---- 常量 ----
static const int EV_MAX = 16;          // 事件环形缓冲
static const int TICK_MS = 250;        // 采样周期
static const int HEARTBEAT_MS = 1000;  // 心跳写盘周期

// ---- 状态 ----
struct GameEvent
{
	int s;                // 单调 seq
	long long t;          // unix 秒
	char e[32];           // 事件名
	char a[128];          // 参数
};
static GameEvent g_events[EV_MAX];
static int g_ev_head = 0;   // 下一写入位置
static int g_ev_count = 0;
static int g_seq = 0;

struct Snapshot
{
	int have;             // 本轮是否读到有效数据
	char chr[16];         // Michael / Franklin / Trevor
	int hp;               // 0-100（玩家 ped 满血 200，折算百分比）
	int armor;            // 0-100
	int money;            // 当前角色总现金
	int wanted;           // 0-5
	int dead;             // wasted 界面中
	int busted;
	int in_veh;
	char veh_name[64];    // 大写车型名（GXT label）
	int speed_kmh;
	int veh_health;       // 车身血量（整型）
	char zone[96];        // 区域显示名
	char street[96];      // 街道显示名
};
static Snapshot g_cur;      // 上一 tick 快照
static int g_have_prev = 0;

static char g_state_path[MAX_PATH];   // 最终 JSON
static char g_tmp_path[MAX_PATH];     // 写临时文件
static char g_log_path[MAX_PATH];
static unsigned long long g_last_write_ms = 0;
static char g_pending_zone[96];       // 换区防抖：候选区名
static int g_zone_pending = 0;        // 候选区待确认
static int g_pending_events = 0;      // 本 tick 有新事件，立即写盘

// ---- 小工具 ----
static void gb_log(const char *msg)
{
	FILE *f = fopen(g_log_path, "a");
	if (!f)
		return;
	fprintf(f, "[%lld] %s\n", (long long)time(NULL), msg);
	fclose(f);
}

static void gb_log2(const char *msg, const char *arg)
{
	char line[512];
	_snprintf(line, sizeof(line), "%s%s", msg, arg ? arg : "(null)");
	line[sizeof(line) - 1] = 0;
	gb_log(line);
}

// JSON 字符串转义（引号/反斜杠/控制字符），返回写入长度
static int json_escape(char *dst, int dstcap, const char *src)
{
	int n = 0;
	for (const unsigned char *p = (const unsigned char *)src; *p && n < dstcap - 8; p++)
	{
		unsigned char c = *p;
		if (c == '"' || c == '\\')
		{
			dst[n++] = '\\';
			dst[n++] = (char)c;
		}
		else if (c < 0x20)
		{
			n += _snprintf(dst + n, 8, "\\u%04x", c);
		}
		else
		{
			dst[n++] = (char)c;
		}
	}
	dst[n] = 0;
	return n;
}

static void push_event(const char *name, const char *arg)
{
	GameEvent &ev = g_events[g_ev_head];
	g_ev_head = (g_ev_head + 1) % EV_MAX;
	if (g_ev_count < EV_MAX)
		g_ev_count++;
	ev.s = ++g_seq;
	ev.t = (long long)time(NULL);
	_snprintf(ev.e, sizeof(ev.e), "%s", name);
	if (!arg)
		arg = "";
	json_escape(ev.a, sizeof(ev.a), arg);
	g_pending_events = 1; // 事件立即写盘
}

// 把当前快照 + 环形事件写成 JSON（临时文件 → 原子替换）
static void write_state(void)
{
	if (!g_state_path[0])
		return;
	FILE *f = fopen(g_tmp_path, "wb");
	if (!f)
	{
		gb_log("open tmp state failed");
		return;
	}
	long long ts = (long long)time(NULL);
	fprintf(f,
		"{\"v\":1,\"game\":\"gta5\",\"ts\":%lld,\"uptime\":%d,"
		"\"player\":{\"char\":\"%s\",\"hp\":%d,\"armor\":%d,\"money\":%d,"
		"\"wanted\":%d,\"dead\":%s,\"busted\":%s},"
		"\"vehicle\":{\"in\":%s,\"name\":\"%s\",\"speed_kmh\":%d,\"body\":%d},"
		"\"place\":{\"zone\":\"%s\",\"street\":\"%s\"},",
		ts, (int)(GetTickCount64() / 1000),
		g_cur.chr, g_cur.hp, g_cur.armor, g_cur.money,
		g_cur.wanted, g_cur.dead ? "true" : "false", g_cur.busted ? "true" : "false",
		g_cur.in_veh ? "true" : "false", g_cur.veh_name, g_cur.speed_kmh, g_cur.veh_health,
		g_cur.zone, g_cur.street);
	if (g_ev_count <= 0)
	{
		fprintf(f, "\"events\":[],\"seq\":%d}", g_seq);
	}
	else
	{
		fprintf(f, "\"events\":[");
		for (int i = 0; i < g_ev_count; i++)
		{
			const GameEvent &ev = g_events[(g_ev_head - g_ev_count + EV_MAX + i) % EV_MAX];
			fprintf(f, "%s{\"s\":%d,\"t\":%lld,\"e\":\"%s\",\"a\":\"%s\"}",
				i ? "," : "", ev.s, ev.t, ev.e, ev.a);
		}
		fprintf(f, "],\"seq\":%d}", g_seq);
	}
	fclose(f);
	if (!MoveFileExA(g_tmp_path, g_state_path, MOVEFILE_REPLACE_EXISTING))
		gb_log("atomic replace failed");
	g_last_write_ms = GetTickCount64();
}

// 安全读游戏返回的 char*（立即拷出）
static void copy_game_str(char *dst, int cap, const char *src)
{
	if (!dst || cap <= 0)
		return;
	dst[0] = 0;
	if (!src)
		return;
	// 游戏字符串按 ASCII/UTF-8 处理，最多拷 cap-1 字节
	int n = 0;
	while (src[n] && n < cap - 1)
	{
		dst[n] = src[n];
		n++;
	}
	dst[n] = 0;
}

// ---- 周期诊断（两个循环共用，10s 一条）----
static void diag(unsigned long long now)
{
	static unsigned long long last = 0;
	if (now - last < 10000)
		return;
	last = now;
	Player p = N_PLAYER_ID();
	Ped ped = N_PLAYER_PED_ID();
	int ped_ok = (ped && N_DOES_ENTITY_EXIST(ped)) ? 1 : 0;
	char line[160];
	_snprintf(line, sizeof(line),
		"diag: sess=%d pid=%d playing=%d ped_ok=%d hp=%d",
		N_NETWORK_IS_SESSION_STARTED() ? 1 : 0, p,
		ped_ok ? N_IS_PLAYER_PLAYING(p) : 0, ped_ok,
		ped_ok ? N_GET_ENTITY_HEALTH(ped) : -1);
	gb_log(line);
}

// ---- 采样一个 tick ----
static void tick(void)
{
	if (N_NETWORK_IS_SESSION_STARTED())
		return; // 进了线上会话：不写（SHV 本身会杀游戏）

	// 注意：PLAYER_ID() 的 0 是合法的本地玩家索引，不能当无效值
	Player player = N_PLAYER_ID();
	Ped ped = N_PLAYER_PED_ID();
	if (ped == 0 || !N_DOES_ENTITY_EXIST(ped))
		return; // 读条/菜单里没有玩家实体

	Snapshot sn;
	memset(&sn, 0, sizeof(sn));

	// 主角：ped 模型 hash → player_zero/one/two
	Hash model = N_GET_ENTITY_MODEL(ped);
	if (model == N_GET_HASH_KEY("player_zero"))
		_snprintf(sn.chr, sizeof(sn.chr), "Michael");
	else if (model == N_GET_HASH_KEY("player_one"))
		_snprintf(sn.chr, sizeof(sn.chr), "Franklin");
	else if (model == N_GET_HASH_KEY("player_two"))
		_snprintf(sn.chr, sizeof(sn.chr), "Trevor");
	else
		_snprintf(sn.chr, sizeof(sn.chr), "Online?");

	// 血量：玩家 ped 满血 200 → 折算 0-100；护甲原生 0-100
	int hp_raw = N_GET_ENTITY_HEALTH(ped);
	if (hp_raw < 0)
		hp_raw = 0;
	sn.hp = hp_raw / 2;
	if (sn.hp > 100)
		sn.hp = 100;
	sn.armor = N_GET_PED_ARMOUR(ped);

	// 现金：当前角色的 SPx_TOTAL_CASH
	char stat[32];
	_snprintf(stat, sizeof(stat), "SP%d_TOTAL_CASH",
		!strcmp(sn.chr, "Franklin") ? 1 : (!strcmp(sn.chr, "Trevor") ? 2 : 0));
	int money = 0;
	N_STAT_GET_INT(N_GET_HASH_KEY(stat), &money);
	sn.money = money;

	sn.wanted = N_GET_PLAYER_WANTED_LEVEL(player);
	if (sn.wanted < 0)
		sn.wanted = 0;
	if (sn.wanted > 5)
		sn.wanted = 5;
	sn.dead = N_IS_PLAYER_DEAD(player) ? 1 : 0;
	sn.busted = N_IS_PLAYER_BEING_ARRESTED(player) ? 1 : 0;

	// 位置
	Vector3 c = N_GET_ENTITY_COORDS(ped);
	const char *zone_label = N_GET_NAME_OF_ZONE(c.x, c.y, c.z);
	if (zone_label && zone_label[0])
	{
		const char *disp = N_GET_FILENAME_FOR_AUDIO_CONVERSATION(zone_label);
		copy_game_str(sn.zone, sizeof(sn.zone), disp ? disp : zone_label);
	}
	Hash street_h = 0, cross_h = 0;
	N_GET_STREET_NAME_AT_COORD(c.x, c.y, c.z, &street_h, &cross_h);
	if (street_h)
	{
		const char *s = N_GET_STREET_NAME_FROM_HASH_KEY(street_h);
		copy_game_str(sn.street, sizeof(sn.street), s);
	}

	// 载具
	if (N_IS_PED_IN_ANY_VEHICLE(ped))
	{
		Vehicle veh = N_GET_VEHICLE_PED_IS_IN(ped);
		if (veh && N_DOES_ENTITY_EXIST(veh))
		{
			sn.in_veh = 1;
			const char *vn = N_GET_DISPLAY_NAME_FROM_VEHICLE_MODEL(N_GET_ENTITY_MODEL(veh));
			copy_game_str(sn.veh_name, sizeof(sn.veh_name), vn);
			float sp = N_GET_ENTITY_SPEED(veh) * 3.6f; // m/s → km/h
			sn.speed_kmh = (int)(sp < 0 ? 0 : sp);
			float bh = N_GET_VEHICLE_BODY_HEALTH(veh);
			sn.veh_health = (int)(bh < 0 ? 0 : bh);
		}
	}

	// 差分 → 事件（首 tick 只建基线不发事件）
	if (g_have_prev)
	{
		const Snapshot &p = g_cur;
		if (sn.dead && !p.dead)
			push_event("wasted", "");
		if (sn.busted && !p.busted)
			push_event("busted", "");
		if (sn.wanted > p.wanted && sn.wanted > 0)
		{
			char a[16];
			_snprintf(a, sizeof(a), "%d", sn.wanted);
			push_event("wanted_rise", a);
		}
		else if (p.wanted > 0 && sn.wanted == 0)
		{
			push_event("wanted_clear", "");
		}
		if (sn.in_veh && !p.in_veh)
			push_event("vehicle_enter", sn.veh_name);
		else if (!sn.in_veh && p.in_veh)
			push_event("vehicle_exit", p.veh_name);
		if (sn.chr[0] && strcmp(sn.chr, p.chr) && strcmp(sn.chr, "Online?") && strcmp(p.chr, "Online?"))
			push_event("char_switch", sn.chr);
		// 换区需连续两 tick 一致才发（加载/切场景时防抖）
		if (sn.zone[0] && strcmp(sn.zone, p.zone) && strcmp(sn.zone, g_pending_zone))
		{
			_snprintf(g_pending_zone, sizeof(g_pending_zone), "%s", sn.zone);
			g_zone_pending = 1;
		}
		else if (g_zone_pending && sn.zone[0] && !strcmp(sn.zone, g_pending_zone))
		{
			push_event("zone_change", sn.zone);
			g_zone_pending = 0;
		}
	}
	else
	{
		// 基线：把当前区记为已确认
		_snprintf(g_pending_zone, sizeof(g_pending_zone), "%s", sn.zone);
	}

	g_cur = sn;
	g_have_prev = 1;

	unsigned long long now = GetTickCount64();
	if (g_pending_events)
	{
		g_pending_events = 0;
		write_state(); // 事件立即写
	}
	else if (now - g_last_write_ms >= HEARTBEAT_MS)
	{
		write_state(); // 1Hz 心跳，维持 mtime 新鲜度
	}
}

// ---- 入口 ----
static HMODULE g_hmod = NULL;

static void resolve_paths(void)
{
	char dll[MAX_PATH];
	if (!GetModuleFileNameA(g_hmod, dll, MAX_PATH) || !strrchr(dll, '\\'))
		GetCurrentDirectoryA(MAX_PATH, dll); // 兜底：游戏目录
	char *slash = strrchr(dll, '\\');
	if (slash)
		*slash = 0;
	_snprintf(g_state_path, sizeof(g_state_path), "%s\\%s", dll, "game_buddy_state_gta5.json");
	_snprintf(g_tmp_path, sizeof(g_tmp_path), "%s\\%s", dll, "game_buddy_state_gta5.json.tmp");
	_snprintf(g_log_path, sizeof(g_log_path), "%s\\%s", dll, "gta5_game_state.log");
}

void ScriptMain(void)
{
	resolve_paths();
	gb_log2("gta5_game_state init", "");

	// 等玩家实体可用（读条/菜单里没有 ped；任务脚本接管时
	// IS_PLAYER_PLAYING 会 false，所以只认实体存在 + 存活）
	for (;;)
	{
		WAIT(TICK_MS);
		diag(GetTickCount64());
		Ped ped = N_PLAYER_PED_ID();
		if (ped && N_DOES_ENTITY_EXIST(ped) && N_GET_ENTITY_HEALTH(ped) > 0)
			break;
	}

	gb_log2("state file: ", g_state_path);
	memset(&g_cur, 0, sizeof(g_cur));
	for (;;)
	{
		diag(GetTickCount64());
		tick();
		WAIT(TICK_MS);
	}
}

BOOL APIENTRY DllMain(HMODULE hInstance, DWORD reason, LPVOID lpReserved)
{
	switch (reason)
	{
	case DLL_PROCESS_ATTACH:
		g_hmod = hInstance;
		scriptRegister(hInstance, ScriptMain);
		break;
	case DLL_PROCESS_DETACH:
		scriptUnregister(hInstance);
		break;
	}
	return TRUE;
}
