-- mod_meet -- meet's own prosody module (DM-179).
--
-- Jitsi is configured, not forked (par0 3 item 9): this file is mounted
-- read-only into /prosody-plugins-custom and loaded on the main MUC
-- component (XMPP_MUC_MODULES=meet). It tells app, over HTTP, what prosody
-- sees and what Jitsi has no event for (DM-170 item 3):
--
-- * "entered" and "left" of a PERSON -- the participant id of the entry token
--   (session.jitsi_meet_context_user.id) -- in a room: the main room or a
--   breakout room. People are counted, not connections (TZ 5.3): "entered"
--   when the person's first session joins the room, "left" when the last
--   one leaves. A session without a token's context (focus, the bridge) is
--   no person and is not told;
-- * a destroyed room and its reason: app tells "the host ended it" from "it
--   emptied" (DM-170 addition of 28.11). Before that, every person the room
--   still counts gets its "left": whether prosody fires muc-occupant-left for
--   them on destroy or not, the interval closes.
--
-- Every fact has a key made once (a UUID); a failed call is sent again with
-- the same key, after 1, 2, 4 ... 64 s; a 4xx is not sent again. app writes a
-- fact once per key. The rooms of jicofo's health checks are never told.
--
-- Options (GLOBAL_CONFIG of the image, compose): meet_api -- the internal
-- path of app; meet_api_secret -- MEET_PROSODY_SECRET, sent in X-Meet-Prosody,
-- never logged; meet_breakout_muc -- the breakout rooms' component.
--
-- KNOWN CEILING
--   1. Mechanics: the count of people per room lives in this process. A
--      restart of prosody while people are in a room loses it: their "left"
--      is never sent, their intervals stay open; when they come back they
--      enter again.
--   2. Status: acknowledged by design.
--   3. Task: none -- a store of the count outside prosody is a feature of its
--      own; to be filed by the dispatcher when the trigger below is seen.
--   4. Trigger: an "entered" in the feed of a person whose previous
--      "entered" in the same room has no "left", after a restart of prosody.
--   5. Agreed form of the fix: at its start, the module asks app for who is
--      inside each room it hosts and settles them -- app closes intervals of
--      rooms prosody no longer has.
--   6. Rejected: a queue on prosody's disk (gate of DM-179, item 4) -- it
--      keeps unsent calls, not the count, and a restart would still lose who
--      is inside.

local http = require "net.http";
local json = require "cjson.safe";
local timer = require "util.timer";
local uuid = require "util.uuid".generate;
local jid_node = require "util.jid".node;
local jid_host = require "util.jid".host;
local time_now = require "util.time".now;

local util = module:require "util";
local is_healthcheck_room = util.is_healthcheck_room;

local api = module:get_option_string("meet_api");
local secret = module:get_option_string("meet_api_secret");
local breakout_host = module:get_option_string("meet_breakout_muc");
local main_host = module.host;

local MAX_TRIES = 8; -- 1 + 2 + ... + 64 s: about two minutes

if not api or not secret or not breakout_host then
    module:log("error", "meet_api, meet_api_secret or meet_breakout_muc not set: not loaded");
    return;
end

-- room jid -> { [participant id] = sessions in the room }
local inside = {};
-- room jid -> { [occupant nick] = participant id }
local by_nick = {};
-- room jid -> its main room's jid, found at the room's first movement: when a
-- main room is destroyed its breakout rooms go after it, and by then it may
-- no longer be found among the rooms.
local main_of = {};

local function now_iso()
    local t = time_now();
    local ms = math.floor((t - math.floor(t)) * 1000);
    return os.date("!%Y-%m-%dT%H:%M:%S", math.floor(t)) .. string.format(".%03dZ", ms);
end

local function post(path, body, tries)
    local tries_made = tries or 1;
    http.request(api .. path, {
        method = "POST";
        body = json.encode(body);
        headers = {
            ["Content-Type"] = "application/json";
            ["X-Meet-Prosody"] = secret;
        };
    }, function (_, code)
        if code and code >= 200 and code < 300 then
            return;
        end
        if (code == nil or code == 0 or code >= 500) and tries_made < MAX_TRIES then
            timer.add_task(2 ^ (tries_made - 1), function ()
                post(path, body, tries_made + 1);
            end);
            return;
        end
        module:log("error", "meet: %s answered %s after %d tries", path, tostring(code), tries_made);
    end);
end

-- The main room of a room: itself on the main component; for a breakout room,
-- the main room whose breakout rooms name it (mod_muc_breakout_rooms keeps
-- them in main_room._data.breakout_rooms).
local function main_room_of(room_jid)
    if jid_host(room_jid) == main_host then
        return room_jid;
    end
    local muc = prosody.hosts[main_host] and prosody.hosts[main_host].modules.muc;
    if not muc then
        return nil;
    end
    for room in muc.each_room() do
        local breakouts = room._data and room._data.breakout_rooms;
        if breakouts and breakouts[room_jid] then
            return room.jid;
        end
    end
    return nil;
end

local function movement(kind, room_jid, participant_id)
    local main = main_of[room_jid] or main_room_of(room_jid);
    main_of[room_jid] = main;
    if not main then
        module:log("warn", "meet: no main room for %s", room_jid);
        return;
    end
    post("/events", {
        kind = kind;
        room = jid_node(room_jid);
        main_room = jid_node(main);
        participant_id = participant_id;
        at = now_iso();
        key = uuid();
    });
end

local function on_joined(event)
    local room, occupant, session = event.room, event.occupant, event.origin;
    if is_healthcheck_room(room.jid) then
        return;
    end
    local user = session and session.jitsi_meet_context_user;
    local participant_id = user and user.id;
    if not participant_id then
        return; -- focus, the bridge: no person
    end
    participant_id = tostring(participant_id);
    by_nick[room.jid] = by_nick[room.jid] or {};
    by_nick[room.jid][occupant.nick] = participant_id;
    local counts = inside[room.jid] or {};
    inside[room.jid] = counts;
    counts[participant_id] = (counts[participant_id] or 0) + 1;
    if counts[participant_id] == 1 then
        movement("entered", room.jid, participant_id);
    end
end

local function on_left(event)
    local room, occupant = event.room, event.occupant;
    local nicks = by_nick[room.jid];
    local participant_id = nicks and nicks[occupant.nick];
    if not participant_id then
        return;
    end
    nicks[occupant.nick] = nil;
    local counts = inside[room.jid];
    if not counts or not counts[participant_id] then
        return;
    end
    counts[participant_id] = counts[participant_id] - 1;
    if counts[participant_id] <= 0 then
        counts[participant_id] = nil;
        movement("left", room.jid, participant_id);
    end
end

local function on_destroyed(event)
    local room = event.room;
    if is_healthcheck_room(room.jid) then
        return;
    end
    for participant_id in pairs(inside[room.jid] or {}) do
        movement("left", room.jid, participant_id);
    end
    inside[room.jid] = nil;
    by_nick[room.jid] = nil;
    main_of[room.jid] = nil;
    post("/destroyed", { room = jid_node(room.jid); reason = event.reason; at = now_iso() });
end

local function hook_on(host_module)
    host_module:hook("muc-occupant-joined", on_joined, -1);
    host_module:hook("muc-occupant-left", on_left, -1);
    -- before mod_muc_breakout_rooms (1) and prosody (0) clear the room
    host_module:hook("muc-room-destroyed", on_destroyed, 2);
end

hook_on(module);
hook_on(module:context(breakout_host));

-- the stack job reads this line: the module is loaded, not only present
module:log("info", "loaded");
