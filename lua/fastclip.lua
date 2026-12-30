-- FastClip - keyboard video clipper panel for VLC 3 on Windows.
-- Keys are handled by the hidden FastClip helper; this panel starts/stops it,
-- shows the latest state, and lets you replay or jump to saved clips.

local M = {}

M.HELPER_STALE_SECONDS = 7
M.MAX_CLIP_ROWS = 6
M.HOTKEY_HELP = "B = start, B again = end + loop   |   A = previous frame (E = VLC next frame)   |   N = save clip / next clip while playing   |   C = clips (Left/Right choose, C again loop, F full, A all)   |   M = replay loop   |   L = loop clip under playback   |   V = stop / close"
M.INSTRUCTIONS = "Press B at the clip start and B again at the end: VLC loops that part right away. Press N to save it as clip 1, 2, 3... Press C to open your saved clips: Left/Right choose, press C again to loop the chosen clip, F plays it full once, A plays all saved clips full. While a saved clip loops or plays, press N to jump to the next saved clip at once (it wraps around); the bar counts down to the next clip when playing all. Videos that already have saved clips show the bar automatically; a new video with no clips keeps the bar hidden and its keys off until you click View > FastClip once. When normal playback enters one of your saved clips, the bar shows that clip number with L loop and B start / end: press L (or click L loop) to stay looping that clip, or press B (or click B start / end) to mark a new clip inside it; when playback leaves the clip the bar resets to normal. Press E (VLC's own next frame) or A (previous frame) to step frame by frame; frame stepping is never shown on the bar. When a new clip is looping and not saved yet, the bar shows the times and a + and - button beside each edge: click them to move that edge by 1 second; VLC jumps to the new edge paused and the loop stays armed (press Space to play). Below the clip bar a separate mouse-only bar pops up while you move the mouse over the VLC window and hides about 2 seconds after the mouse stops; while the mouse hovers on that bar it stays visible: -10s, -5s, -3s, -1s, Play/Pause, +1s, +3s, +5s, +10s, Slower, 1.00x, Faster and 1x. Clicking any minus button reveals a small loop button directly underneath it (for example -3s then loop 3s). Click that loop button to repeat the last 10, 5, 3 or 1 seconds again and again until you click it again; its button lights up while that loop is on. Slower and Faster change the speed by exactly 0.05x per click, and 1x returns to normal speed (restart VLC once after installing so its Lua CLI loads). Every key on the bar is also clickable: click B, N, C, M, V, F, A, L or Left/Right on the bar to do the same with the mouse. Keys work while VLC is the active window. Each VLC window keeps its own clips and plays only in its own window."

local active_dialog = nil
local request_seq = 0
local activate_seq = 0

local function open_file(path, mode)
    -- vlc.io.open uses VLC's Unicode-aware file layer.
    return vlc.io.open(path, mode)
end

local function sanitize(value)
    if value == nil then
        return ""
    end
    local text = tostring(value)
    text = text:gsub("[\r\n]+", " ")
    return (text:match("^%s*(.-)%s*$")) or ""
end

function M.parse_kv(text)
    local values = {}
    if type(text) ~= "string" then
        return values
    end
    for raw_line in (text .. "\n"):gmatch("(.-)\n") do
        local line = raw_line:gsub("\r$", "")
        local pos = line:find("=", 1, true)
        if pos then
            values[line:sub(1, pos - 1)] = line:sub(pos + 1)
        end
    end
    return values
end

function M.read_kv_file(path)
    local handle = open_file(path, "rb")
    if not handle then
        return nil
    end
    local text = handle:read("*a")
    handle:close()
    return M.parse_kv(text or "")
end

function M.read_text_file(path)
    if not path or path == "" then
        return nil
    end
    local handle = open_file(path, "rb")
    if not handle then
        return nil
    end
    local text = handle:read("*a")
    handle:close()
    return text
end

function M.file_exists(path)
    if not path or path == "" then
        return false
    end
    local handle = open_file(path, "rb")
    if handle then
        handle:close()
        return true
    end
    return false
end

function M.write_text(path, text)
    local handle = open_file(path, "wb")
    if not handle then
        return false
    end
    handle:write(text or "")
    handle:close()
    return true
end

function M.data_dir()
    local override = os.getenv("FASTCLIP_VLC_DATA_DIR")
    if override and override ~= "" then
        return override
    end
    local localappdata = os.getenv("LOCALAPPDATA")
    if localappdata and localappdata ~= "" then
        return localappdata .. "\\FastClip"
    end
    local profile = os.getenv("USERPROFILE")
    if profile and profile ~= "" then
        return profile .. "\\AppData\\Local\\FastClip"
    end
    return "FastClip"
end

function M.basename(path)
    path = sanitize(path)
    return path:match("([^\\/]+)$") or path
end

function M.utf8_truncate(text, limit)
    text = sanitize(text)
    if #text <= limit then
        return text
    end
    local i, count, last = 1, 0, 0
    while i <= #text and count < limit do
        local b = string.byte(text, i) or 0
        local step = 1
        if b >= 240 then
            step = 4
        elseif b >= 224 then
            step = 3
        elseif b >= 192 then
            step = 2
        end
        i = i + step
        count = count + 1
        last = i - 1
    end
    return text:sub(1, last) .. "..."
end

function M.fmt_time(seconds)
    local value = tonumber(seconds)
    if not value or value < 0 then
        return ""
    end
    value = math.floor(value)
    local hours = math.floor(value / 3600)
    local minutes = math.floor((value % 3600) / 60)
    local secs = value % 60
    if hours > 0 then
        return string.format("%02d:%02d:%02d", hours, minutes, secs)
    end
    return string.format("%02d:%02d", minutes, secs)
end

function M.parse_clips(text, limit)
    local clips = {}
    if type(text) ~= "string" then
        return clips
    end
    for raw_line in (text .. "\n"):gmatch("(.-)\n") do
        local line = raw_line:gsub("\r$", "")
        local number, start_s, end_s, file = line:match("^(%d+)\t([%d%.]+)\t([%d%.]+)\t(.*)$")
        if number then
            local entry = {
                number = tonumber(number),
                start = tonumber(start_s),
                ["end"] = tonumber(end_s),
                file = sanitize(file),
            }
            if entry.number and entry.start and entry["end"] and entry["end"] > entry.start then
                clips[#clips + 1] = entry
            end
        end
    end
    -- Newest (highest number) first.
    table.sort(clips, function(a, b)
        return a.number > b.number
    end)
    local max_rows = limit or M.MAX_CLIP_ROWS
    while #clips > max_rows do
        table.remove(clips)
    end
    return clips
end

function M.read_clips(clips_file, limit)
    local text = M.read_text_file(clips_file)
    if not text then
        return {}
    end
    return M.parse_clips(text, limit)
end

function M.write_request(data_dir, action, number)
    if action ~= "loop" and action ~= "jump" then
        return false
    end
    local numeric = tonumber(number)
    if not numeric or numeric <= 0 then
        return false
    end
    request_seq = request_seq + 1
    local nonce = tostring(os.time()) .. "-" .. tostring(request_seq)
    local text = "action=" .. action .. "\nnumber=" .. tostring(math.floor(numeric))
        .. "\nnonce=" .. nonce .. "\n"
    return M.write_text(data_dir .. "\\request.ini", text)
end

function M.is_helper_active(state, now)
    if type(state) ~= "table" or state.status ~= "running" then
        return false
    end
    local updated = tonumber(state.updated or "")
    if not updated then
        return false
    end
    local age = (now or os.time()) - updated
    return age >= -5 and age <= M.HELPER_STALE_SECONDS
end

function M.find_pythonw(data_dir)
    local config = M.read_kv_file(data_dir .. "\\config.ini") or {}
    local candidates = {}
    local env_pythonw = os.getenv("FASTCLIP_PYTHONW")
    if env_pythonw and env_pythonw ~= "" then
        candidates[#candidates + 1] = env_pythonw
    end
    if config.pythonw and config.pythonw ~= "" then
        candidates[#candidates + 1] = config.pythonw
    end
    local localappdata = os.getenv("LOCALAPPDATA")
    if localappdata and localappdata ~= "" then
        for _, version in ipairs({ "Python313", "Python312", "Python311", "Python310" }) do
            candidates[#candidates + 1] = localappdata .. "\\Programs\\Python\\" .. version .. "\\pythonw.exe"
        end
    end
    candidates[#candidates + 1] = "C:\\Python312\\pythonw.exe"
    candidates[#candidates + 1] = "C:\\Python311\\pythonw.exe"
    for _, path in ipairs(candidates) do
        if M.file_exists(path) then
            return path
        end
    end
    return nil
end

local function state_phase(state, active_a, preview)
    local phase = sanitize(state.phase)
    if phase ~= "" then
        return phase
    end
    -- Older state files: derive the phase from the basic flags.
    if preview == "1" then
        return "looping"
    end
    if active_a ~= "" then
        return "start"
    end
    if sanitize(state.last_start) ~= "" then
        if sanitize(state.last_saved) == "1" then
            return "saved"
        end
        return "marked"
    end
    return "idle"
end

function M.describe_state(state, now)
    local info = {
        active = false,
        helper = "Helper: not running",
        video = "Video: no video playing",
        point = "Start: not set  (press B at the clip start)",
        clip = "Clip: none marked yet",
        folder = "Clips folder: will be created beside the video",
        activity = "Open a video, then press B at the clip start.",
        error = false,
    }
    if type(state) ~= "table" or next(state) == nil then
        return info
    end
    local status = sanitize(state.status)
    local message = sanitize(state.message)
    local updated = tonumber(state.updated or "")
    local age = updated and ((now or os.time()) - updated) or nil

    if status == "running" then
        if M.is_helper_active(state, now) then
            info.active = true
            info.helper = "Helper: ACTIVE - keyboard clipping is ready"
        else
            info.helper = "Helper: not responding"
            info.activity = "Click Start Keyboard Clipping to restart the helper."
            info.error = true
        end
    elseif status == "error" then
        info.helper = "Helper: NOT CONNECTED"
        info.error = true
        if message ~= "" then
            info.activity = message
        else
            info.activity = "Click Start Keyboard Clipping to try again. If it stays offline, restart VLC."
        end
    elseif status == "stopped" then
        info.helper = "Helper: stopped"
        if message ~= "" then
            info.activity = message
        end
    else
        info.helper = "Helper: not running"
    end

    local video = sanitize(state.video)
    if video ~= "" then
        info.video = "Video: " .. M.utf8_truncate(M.basename(video), 58)
    end

    local a_text = sanitize(state.a_text)
    local start_s = sanitize(state.last_start)
    local end_s = sanitize(state.last_end)
    local has_range = start_s ~= "" and end_s ~= "" and tonumber(start_s) and tonumber(end_s)
    local range_text = ""
    if has_range then
        range_text = M.fmt_time(start_s) .. " - " .. M.fmt_time(end_s)
    end
    local last_clip = sanitize(state.last_clip)
    local saved = sanitize(state.last_saved) == "1"
    local saving = sanitize(state.saving)
    local preview = sanitize(state.preview)
    local phase = state_phase(state, a_text, preview)
    local picker_clip = sanitize(state.picker_clip)
    local play_mode = sanitize(state.play_mode)
    local play_clip = sanitize(state.play_clip)
    local play_pos = sanitize(state.play_pos)
    local play_total = sanitize(state.play_total)

    if a_text ~= "" then
        info.point = "Start marked: " .. a_text .. "  (press B again at the clip end to loop it)"
    elseif info.active then
        info.point = "Start: not set  (press B at the clip start)"
    else
        info.point = "Start: not set"
    end

    if saving ~= "" and range_text ~= "" then
        info.clip = "Saving clip #" .. saving .. "  " .. range_text .. " ..."
    elseif phase == "playing_all" and play_clip ~= "" and range_text ~= "" then
        info.clip = "Playing all clips " .. play_pos .. "/" .. play_total .. "  |  clip #" .. play_clip .. "  " .. range_text
    elseif phase == "playing_full" and play_clip ~= "" and range_text ~= "" then
        info.clip = "Playing clip #" .. play_clip .. " FULL  " .. range_text
    elseif phase == "picking" and picker_clip ~= "" then
        info.clip = "Picker: clip #" .. picker_clip .. "  (C loop, F full, A play all, Left/Right choose)"
    elseif phase == "looping" and range_text ~= "" then
        if saved and last_clip ~= "" then
            info.clip = "Looping clip #" .. last_clip .. "  " .. range_text .. "  (saved)"
        else
            info.clip = "Looping  " .. range_text .. "  (not saved yet)"
        end
    elseif phase == "marked" and range_text ~= "" then
        info.clip = "Marked loop  " .. range_text .. "  (not saved yet)"
    elseif saved and last_clip ~= "" and range_text ~= "" then
        info.clip = "Last saved clip: #" .. last_clip .. "  " .. range_text
    elseif range_text ~= "" and phase ~= "looping" then
        info.clip = "Marked loop  " .. range_text .. "  (not saved yet)"
    end

    local output_dir = sanitize(state.output_dir)
    if output_dir ~= "" then
        info.folder = "Clips folder: " .. M.utf8_truncate(output_dir, 70)
    end

    if info.active then
        local action = sanitize(state.last_action)
        local known_messages = {
            [""] = true, ["Ready"] = true, ["Ready for end"] = true, ["ok"] = true,
            ["saving"] = true, ["marked"] = true, ["preview loop"] = true,
            ["picking"] = true, ["playing all"] = true, ["playing full"] = true,
        }
        if message ~= "" and not known_messages[message] and saving == "" then
            info.activity = "! " .. M.utf8_truncate(message, 110)
        elseif saving ~= "" then
            info.activity = "Saving clip #" .. saving .. " in the background - the loop keeps playing."
        elseif phase == "picking" then
            info.activity = "Clip picker is open in VLC - Left/Right choose, press C again to loop the clip, F plays it full once, A plays all clips full, V closes."
        elseif phase == "playing_all" then
            info.activity = "Playing all saved clips full (clip " .. play_pos .. " of " .. play_total .. ") - press V to stop clip playback."
        elseif phase == "playing_full" then
            info.activity = "Playing clip #" .. play_clip .. " full once in VLC - press V to stop clip playback."
        elseif phase == "looping" then
            if saved and last_clip ~= "" then
                info.activity = "Loop is ON for saved clip #" .. last_clip .. " - press V to stop, B to mark a new clip."
            else
                info.activity = "Loop is ON - press N to save this clip, V to discard, or B to start a new clip."
            end
        elseif phase == "start" then
            info.activity = "Start is set - play to the clip end and press B again; the clip will loop automatically."
        elseif phase == "marked" then
            info.activity = "Clip is marked but not saved - press M to replay the loop, N to save, V to discard."
        elseif phase == "saved" and last_clip ~= "" then
            info.activity = "Clip #" .. last_clip .. " is saved - press M to replay its loop, or B to mark a new clip."
        elseif action ~= "" then
            info.activity = "Last action: " .. action
        end
    end

    if age and age > M.HELPER_STALE_SECONDS then
        info.folder = info.folder
    end
    return info
end

local function show_message(title, text)
    local dlg = vlc.dialog(title)
    dlg:add_label(text, 1, 1, 1, 1)
    dlg:add_button("OK", function()
        pcall(function()
            dlg:delete()
        end)
        if active_dialog == dlg then
            active_dialog = nil
        end
        vlc.deactivate()
    end, 1, 2, 1, 1)
    dlg:show()
    dlg:update()
    return dlg
end

function M.read_state(data_dir)
    return M.read_kv_file(data_dir .. "\\state.ini") or {}
end

-- VLC's RC interface does not replay the current URI when a client connects
-- mid-playback, so the panel writes a short-lived hint for the helper.
function M.current_uri()
    local ok_item, item = pcall(function()
        return vlc.input.item()
    end)
    if not ok_item or not item then
        return ""
    end
    local ok_uri, uri = pcall(function()
        return item:uri()
    end)
    if ok_uri and uri then
        return uri
    end
    return ""
end

function M.write_video_hint(data_dir, uri)
    local text = "uri=" .. sanitize(uri) .. "\nupdated=" .. tostring(os.time()) .. "\n"
    return M.write_text(data_dir .. "\\video_hint.ini", text)
end

-- Clicking View > FastClip starts FastClip for the video playing right now.
function M.write_activate_hint(data_dir, uri)
    local text_uri = sanitize(uri)
    if text_uri == "" then
        return false
    end
    activate_seq = activate_seq + 1
    local now = os.time()
    local text = "uri=" .. text_uri .. "\nupdated=" .. tostring(now)
        .. "\nnonce=" .. tostring(now) .. "-" .. tostring(activate_seq) .. "\n"
    return M.write_text(data_dir .. "\\activate.ini", text)
end

-- Convert a VLC file:///C:/... URI to the Windows path used in state.ini.
function M.uri_to_path(uri)
    local text = sanitize(uri)
    if text == "" then
        return ""
    end
    local rest = text:match("^[fF][iI][lL][eE]://(.*)$")
    if not rest then
        return ""
    end
    if rest:match("^[lL][oO][cC][aA][lL][hH][oO][sS][tT]/") then
        rest = rest:sub(10)
    elseif rest:sub(1, 1) == "/" then
        rest = rest:sub(2)
    else
        return ""
    end
    if not rest:match("^[A-Za-z]:") then
        return ""
    end
    local out = {}
    local i = 1
    while i <= #rest do
        local c = rest:sub(i, i)
        if c == "%" then
            local n = tonumber(rest:sub(i + 1, i + 2), 16)
            if n then
                out[#out + 1] = string.char(n)
                i = i + 3
            else
                out[#out + 1] = c
                i = i + 1
            end
        elseif c == "/" then
            out[#out + 1] = "\\"
            i = i + 1
        else
            out[#out + 1] = c
            i = i + 1
        end
    end
    return table.concat(out)
end

function M.same_path(a, b)
    local left = sanitize(a):gsub("/", "\\"):lower()
    local right = sanitize(b):gsub("/", "\\"):lower()
    return left ~= "" and left == right
end

-- The helper picks up activate.ini on its next tick. Wait briefly for it to
-- switch to the video in front of us so the panel lists that video's clips
-- immediately instead of the previous video's clips.
function M.wait_for_state_video(data_dir, uri, timeout)
    local expected = M.uri_to_path(uri)
    local state = M.read_state(data_dir)
    if expected == "" or M.same_path(sanitize(state.video), expected) then
        return state
    end
    if not M.is_helper_active(state, os.time()) then
        return state
    end
    local mdate = nil
    local ok_misc, misc = pcall(function()
        return vlc.misc
    end)
    if ok_misc and type(misc) == "table" and type(misc.mdate) == "function" then
        mdate = misc.mdate
    end
    local started = mdate and mdate() or os.clock()
    local limit = timeout or 0.5
    while true do
        local elapsed
        if mdate then
            elapsed = (mdate() - started) / 1000000.0
        else
            elapsed = os.clock() - started
        end
        if elapsed >= limit then
            break
        end
        state = M.read_state(data_dir)
        if M.same_path(sanitize(state.video), expected) then
            return state
        end
    end
    return M.read_state(data_dir)
end

function M.launch_helper(data_dir, pythonw, worker)
    local cmd = 'start "" /B "' .. pythonw .. '" "' .. worker .. '" --data-dir "' .. data_dir .. '"'
    local ok = os.execute(cmd)
    return ok == true or ok == 0
end

function descriptor()
    return {
        title = "FastClip",
        version = "2.8.0",
        author = "FastClip",
        shortdesc = "Keyboard clipping: B mark/loop, N save, C clip picker",
        capabilities = { "menu" },
    }
end

local function slot_summary(entry)
    return string.format("#%d   %s - %s", entry.number, M.fmt_time(entry.start), M.fmt_time(entry["end"]))
end

function activate()
    if active_dialog then
        pcall(function()
            active_dialog:delete()
        end)
        active_dialog = nil
    end

    local data_dir = M.data_dir()
    local worker = data_dir .. "\\fastclip_worker.py"
    local pythonw = M.find_pythonw(data_dir)
    local installed = M.file_exists(worker) and pythonw ~= nil

    M.write_video_hint(data_dir, M.current_uri())
    local state = M.read_state(data_dir)
    local dlg = vlc.dialog("FastClip - Keyboard Video Clipper")
    active_dialog = dlg

    dlg:add_label("FastClip - mark a loop, replay it, save it", 1, 1, 3, 1)
    local helper_label = dlg:add_label("Helper: checking...", 1, 2, 3, 1)
    local video_label = dlg:add_label("Video: ...", 1, 3, 3, 1)
    local point_label = dlg:add_label("Start: not set", 1, 4, 3, 1)
    local clip_label = dlg:add_label("Clip: none marked yet", 1, 5, 3, 1)
    local folder_label = dlg:add_label("Clips folder: ...", 1, 6, 3, 1)
    local activity_label = dlg:add_label(" ", 1, 7, 3, 1)

    dlg:add_label(M.HOTKEY_HELP, 1, 8, 3, 1)
    dlg:add_label(M.INSTRUCTIONS, 1, 9, 3, 1)

    local action_label = dlg:add_label(" ", 1, 10, 3, 1)

    local slots = {}
    local clip_rows = {}

    local function refresh(message)
        local uri = M.current_uri()
        M.write_video_hint(data_dir, uri)
        M.write_activate_hint(data_dir, uri)
        state = M.wait_for_state_video(data_dir, uri, 0.5)
        local info = M.describe_state(state, os.time())
        helper_label:set_text(info.helper)
        video_label:set_text(info.video)
        point_label:set_text(info.point)
        clip_label:set_text(info.clip)
        folder_label:set_text(info.folder)
        activity_label:set_text(info.activity)
        if message then
            action_label:set_text(message)
        end
        local clips = M.read_clips(sanitize(state.clips_file), M.MAX_CLIP_ROWS)
        for i = 1, M.MAX_CLIP_ROWS do
            local entry = clips[i]
            slots[i] = entry
            if entry then
                clip_rows[i].label:set_text(slot_summary(entry))
            elseif i == 1 then
                clip_rows[i].label:set_text("No saved clips for this video yet - press B twice, then N to save.")
            else
                clip_rows[i].label:set_text(" ")
            end
        end
        dlg:update()
    end

    local function start_helper(message)
        if not installed then
            action_label:set_text("FastClip is not installed correctly. Run install.ps1 again, then reopen this panel.")
            dlg:update()
            return
        end
        local uri = M.current_uri()
        M.write_video_hint(data_dir, uri)
        M.write_activate_hint(data_dir, uri)
        local ok = M.launch_helper(data_dir, pythonw, worker)
        if ok then
            action_label:set_text(message or "Keyboard helper is starting...")
        else
            action_label:set_text("Could not start the helper. Run install.ps1 again.")
        end
        dlg:update()
    end

    local function on_clip_button(action, index)
        local entry = slots[index]
        if not entry then
            action_label:set_text("No clip in this row - save a clip first, then press Refresh Status.")
            dlg:update()
            return
        end
        local current = M.read_state(data_dir)
        if not M.is_helper_active(current, os.time()) then
            action_label:set_text("Helper is not active - click Start Keyboard Clipping first.")
            dlg:update()
            return
        end
        if not M.write_request(data_dir, action, entry.number) then
            action_label:set_text("Could not send the request to the helper.")
            dlg:update()
            return
        end
        if action == "loop" then
            action_label:set_text("Replaying clip #" .. entry.number .. " in VLC (loop A-B)...")
        else
            action_label:set_text("Jumping to clip #" .. entry.number .. " start (" .. M.fmt_time(entry.start) .. ")...")
        end
        dlg:update()
    end

    dlg:add_button("Start Keyboard Clipping", function()
        if M.is_helper_active(M.read_state(data_dir), os.time()) then
            refresh("Helper is already active.")
        else
            start_helper("Keyboard helper is starting...")
        end
    end, 1, 11, 3, 1)

    dlg:add_label("Saved clips for this video (newest first) - Loop replays in VLC, Jump goes to its start:", 1, 12, 3, 1)

    clip_rows = {}
    local first_clip_row = 13
    for i = 1, M.MAX_CLIP_ROWS do
        local row = first_clip_row + i - 1
        local label = dlg:add_label(" ", 1, row, 1, 1)
        local loop_button = dlg:add_button("Loop", function()
            on_clip_button("loop", i)
        end, 2, row, 1, 1)
        local jump_button = dlg:add_button("Jump", function()
            on_clip_button("jump", i)
        end, 3, row, 1, 1)
        clip_rows[i] = { label = label, loop_button = loop_button, jump_button = jump_button }
    end

    local controls_row = first_clip_row + M.MAX_CLIP_ROWS
    dlg:add_button("Refresh Status", function()
        refresh("Status refreshed.")
    end, 1, controls_row, 1, 1)

    dlg:add_button("Open Clips Folder", function()
        local current = M.read_state(data_dir)
        local folder = sanitize(current.output_dir)
        if folder == "" then
            action_label:set_text("No clips folder yet - mark a loop with B twice, then press N to save it.")
            dlg:update()
            return
        end
        os.execute('start "" "' .. folder .. '"')
        action_label:set_text("Opening clips folder...")
        dlg:update()
    end, 2, controls_row, 1, 1)

    dlg:add_button("Stop Helper", function()
        M.write_text(data_dir .. "\\stop.flag", "stop\n")
        action_label:set_text("Stopping helper... click Refresh Status to confirm.")
        dlg:update()
    end, 3, controls_row, 1, 1)

    dlg:add_button("Close", function()
        local current = active_dialog
        active_dialog = nil
        if current then
            pcall(function()
                current:delete()
            end)
        end
        vlc.deactivate()
    end, 1, controls_row + 1, 3, 1)

    dlg:show()
    refresh()

    if not installed then
        action_label:set_text("FastClip helper is missing. Copy fastclip_worker.py to " .. data_dir .. " or run install.ps1 again.")
        dlg:update()
        return
    end
    if not M.is_helper_active(state, os.time()) then
        start_helper("Keyboard helper is starting...")
    end
end

function close()
    local dlg = active_dialog
    active_dialog = nil
    if dlg then
        pcall(function()
            dlg:delete()
        end)
    end
    vlc.deactivate()
end

function deactivate()
    local dlg = active_dialog
    active_dialog = nil
    if dlg then
        pcall(function()
            dlg:delete()
        end)
    end
end

FastClip = M
return M
