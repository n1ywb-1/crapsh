local natural_path = assert(vim.env.CRAPSH_PLAN_NATURAL)
local command_path = assert(vim.env.CRAPSH_PLAN_COMMAND)
local action_path = assert(vim.env.CRAPSH_PLAN_ACTION)
local plan_cwd = assert(vim.env.CRAPSH_PLAN_CWD)
local plan_python = assert(vim.env.CRAPSH_PLAN_PYTHON)
local plan_client = assert(vim.env.CRAPSH_PLAN_CLIENT)
local pipe_seed = vim.env.CRAPSH_PLAN_PIPE_SEED == "1"

vim.opt.mouse = "a"
vim.opt.mousemoveevent = false
vim.opt.ttyfast = true
vim.opt.equalalways = true

-- Mint Terminal/VS Code-style terminals expose SGR mouse reporting.
-- Disable all-motion and drag tracking, then enable clicks only.
vim.api.nvim_out_write("\27[?1003l\27[?1002l\27[?1000h\27[?1006h")

-- Neovim must never receive terminal mouse-motion sequences from MINTerm.
-- Click reporting is retained by mouse=a; only mousemoveevent is disabled.

local function edit_path(path)
  vim.cmd("edit " .. vim.fn.fnameescape(path))
  return vim.api.nvim_get_current_buf(), vim.api.nvim_get_current_win()
end

local natural_buf, natural_win = edit_path(natural_path)
vim.bo[natural_buf].filetype = "text"
vim.wo[natural_win].number = true
vim.wo[natural_win].winbar = " Natural-language plan "

vim.cmd("vsplit")
local command_buf, command_win = edit_path(command_path)
vim.bo[command_buf].filetype = "zsh"
vim.wo[command_win].number = true
vim.wo[command_win].winbar = " Shell translation "
vim.bo[command_buf].modifiable = false

vim.api.nvim_set_current_win(natural_win)

local function raw_key(sequence, special)
  for _, mode in ipairs({ "n", "i" }) do
    vim.keymap.set(mode, sequence, special, {
      buffer = natural_buf,
      noremap = true,
      silent = true,
    })
  end
end

for _, entry in ipairs({
  { "\27[A", "<Up>" },
  { "\27OA", "<Up>" },
  { "\27[B", "<Down>" },
  { "\27OB", "<Down>" },
  { "\27[C", "<Right>" },
  { "\27OC", "<Right>" },
  { "\27[D", "<Left>" },
  { "\27OD", "<Left>" },
  { "\27[1;5C", "<C-Right>" },
  { "\27[1;5D", "<C-Left>" },
}) do
  raw_key(entry[1], entry[2])
end

local function layout_planner()
  if exiting then
    return
  end
  if not vim.api.nvim_win_is_valid(natural_win)
    or not vim.api.nvim_win_is_valid(command_win)
  then
    return
  end
  local natural_pos = vim.api.nvim_win_get_position(natural_win)
  local command_pos = vim.api.nvim_win_get_position(command_win)
  local horizontal = natural_pos[1] ~= command_pos[1]
  if horizontal then
    vim.api.nvim_win_call(natural_win, function()
      vim.cmd("wincmd H")
    end)
  end
  vim.cmd("wincmd =")
  vim.schedule(function()
    if
      not exiting
      and vim.api.nvim_win_is_valid(natural_win)
      and vim.api.nvim_win_is_valid(command_win)
    then
      vim.cmd("redraw")
    end
  end)
end

vim.api.nvim_create_autocmd("VimResized", {
  callback = layout_planner,
})
layout_planner()

local previous = vim.api.nvim_buf_get_lines(natural_buf, 0, -1, false)
local revisions = {}
local submitted_revision = {}
local translated = {}
local queue = {}
local active = false
local active_task = nil
local active_job = nil
local exiting = false
local debounce = nil
local spinner_timer = nil
local mouse_capture_timer = nil
local frame = 1
local spinner = { "-", "\\", "|", "/" }
local MAX_CONTEXT_BEFORE = 5
local MAX_CONTEXT_AFTER = 5
local planner_help = "Ctrl-S save | F2 run | F3 autopilot | Leader-pc cancel"
local mouse_capture_path = vim.env.CRAPSH_PLAN_MOUSE_CAPTURE_FILE

local function is_comment(text)
  return text:match("^%s*#") ~= nil
end

local function remove_terminal_protocol(text)
  local cleaned = text
  cleaned = cleaned:gsub("\27%[[0-?]*[ -/]*[@-~]", "")
  cleaned = cleaned:gsub("\27O.", "")
  cleaned = cleaned:gsub("\27%].-\7", "")
  cleaned = cleaned:gsub("\27%].-\27\\", "")
  cleaned = cleaned:gsub("[\1-\8\11\12\14-\31\127]", "")
  return cleaned
end

local function write_mouse_capture()
  if not mouse_capture_path or mouse_capture_path == "" then
    return
  end
  local natural = vim.api.nvim_buf_get_lines(natural_buf, 0, -1, false)
  vim.fn.writefile({
    "command_window="
      .. tostring(vim.api.nvim_get_current_win() == command_win),
    "natural=" .. table.concat(natural, "\n"),
  }, mouse_capture_path)
end

if mouse_capture_path and mouse_capture_path ~= "" then
  vim.api.nvim_create_autocmd("VimLeavePre", {
    once = true,
    callback = write_mouse_capture,
  })
end

vim.api.nvim_create_autocmd("VimLeavePre", {
  once = true,
  callback = function()
    exiting = true
    if debounce then
      debounce:stop()
      debounce:close()
      debounce = nil
    end
    if spinner_timer then
      spinner_timer:stop()
      spinner_timer:close()
    end
    if mouse_capture_timer then
      mouse_capture_timer:stop()
      mouse_capture_timer:close()
    end
    if active_job and active_job > 0 then
      vim.fn.jobstop(active_job)
    end
  end,
})

vim.api.nvim_create_autocmd("VimLeavePre", {
  once = true,
  callback = function()
    vim.api.nvim_out_write("\27[?1003l\27[?1002l\27[?1000l\27[?1006l")
  end,
})

local function sanitize_terminal_protocol()
  local lines = vim.api.nvim_buf_get_lines(natural_buf, 0, -1, false)
  local changed = false
  for index, line in ipairs(lines) do
    local cleaned = remove_terminal_protocol(line)
    if cleaned ~= line then
      lines[index] = cleaned
      changed = true
    end
  end
  if changed then
    vim.api.nvim_buf_set_lines(natural_buf, 0, -1, false, lines)
  end
  return changed
end

local function command_lines()
  local lines = vim.api.nvim_buf_get_lines(command_buf, 0, -1, false)
  if #lines == 1 and lines[1]:match("^# Translated") then
    lines = {}
  end
  return lines
end

local function build_script_context(index)
  local natural = vim.api.nvim_buf_get_lines(natural_buf, 0, -1, false)
  local commands = command_lines()
  local context = {}
  local title = natural[1] or ""
  if is_comment(title) then
    context[#context + 1] = "script title: " .. title
  end

  local start = math.max(1, index - MAX_CONTEXT_BEFORE)
  local finish = math.min(#natural, index + MAX_CONTEXT_AFTER)
  for line_index = start, finish do
    if line_index == index then
      goto continue
    end
    local natural_line = natural[line_index] or ""
    local command_line = commands[line_index] or ""
    if not natural_line:match("^%s*$") then
      context[#context + 1] = "natural: " .. natural_line
    end
    if command_line ~= "" then
      context[#context + 1] = "command: " .. command_line
    end
    ::continue::
  end
  return table.concat(context, "\n")
end

local function set_command(index, command)
  local lines = command_lines()
  while #lines < index do
    table.insert(lines, "")
  end
  lines[index] = command
  vim.bo[command_buf].modifiable = true
  vim.api.nvim_buf_set_lines(command_buf, 0, -1, false, lines)
  vim.bo[command_buf].modifiable = false
  vim.api.nvim_buf_call(command_buf, function()
    vim.cmd("silent! write")
  end)
end

local function update_status()
  if exiting then
    return
  end
  if not vim.api.nvim_win_is_valid(natural_win)
    or not vim.api.nvim_win_is_valid(command_win)
  then
    return
  end
  local current = "Shell translation "
  if active or #queue > 0 then
    current = current
      .. spinner[frame]
      .. " translating "
      .. (active and 1 or 0)
      .. ", queued "
      .. #queue
  else
    current = current .. "ready"
  end
  vim.wo[command_win].winbar = " " .. current .. " "
  vim.wo[natural_win].winbar = " Natural-language plan | " .. planner_help .. " "
  frame = (frame % #spinner) + 1
end

local process_next
process_next = function()
  if active or #queue == 0 then
    update_status()
    return
  end

  local task = table.remove(queue, 1)
  active = true
  active_task = task
  update_status()
  local stdout = {}
  local stderr = {}
  local job = vim.fn.jobstart({
    plan_python,
    plan_client,
    "planline",
    "--cwd",
    plan_cwd,
    "--natural-line",
    task.text,
    "--script-context",
    build_script_context(task.index),
  }, {
    stdout_buffered = true,
    stderr_buffered = true,
    on_stdout = function(_, data)
      stdout = data or {}
    end,
    on_stderr = function(_, data)
      stderr = data or {}
    end,
    on_exit = function(_, code)
      if exiting then
        return
      end
      if active_task ~= task then
        return
      end
      active = false
      active_task = nil
      active_job = nil
      local current = vim.api.nvim_buf_get_lines(natural_buf, 0, -1, false)
      if
        revisions[task.index] == task.revision
        and submitted_revision[task.index] == task.revision
        and current[task.index] == task.text
      then
        local command = stdout[1] or ""
        if code ~= 0 then
          command = "# translation failed: "
            .. table.concat(stderr, " "):gsub("%s+", " ")
          translated[task.index] = false
        else
          translated[task.index] = command ~= ""
        end
        set_command(task.index, command)
      end
      process_next()
    end,
  })
  active_job = job
  if job <= 0 then
    active = false
    active_task = nil
    active_job = nil
    translated[task.index] = false
    set_command(task.index, "# translation failed to start")
    vim.notify("Could not start crapsh planline.", vim.log.levels.ERROR)
    process_next()
  end
end

local function remove_queued_line(index)
  local kept = {}
  for _, task in ipairs(queue) do
    if task.index ~= index then
      kept[#kept + 1] = task
    end
  end
  queue = kept
end

local function cancel_active_line(index)
  if active_task and active_task.index == index then
    if active_job and active_job > 0 then
      vim.fn.jobstop(active_job)
    end
    active = false
    active_task = nil
    active_job = nil
  end
end

local function invalidate_line(index)
  local text = vim.api.nvim_buf_get_lines(
    natural_buf,
    index - 1,
    index,
    false
  )[1] or ""
  revisions[index] = (revisions[index] or 0) + 1
  submitted_revision[index] = -1
  remove_queued_line(index)
  cancel_active_line(index)
  if text:match("^%s*$") then
    translated[index] = true
    set_command(index, "")
  elseif is_comment(text) then
    translated[index] = true
    set_command(index, text)
  else
    translated[index] = false
    set_command(index, "")
  end
  update_status()
  process_next()
end

local function leave_line(index)
  local text = vim.api.nvim_buf_get_lines(
    natural_buf,
    index - 1,
    index,
    false
  )[1] or ""
  if text:match("^%s*$") then
    translated[index] = true
    set_command(index, "")
    return
  end
  if is_comment(text) then
    translated[index] = true
    set_command(index, text)
    return
  end
  if submitted_revision[index] == revisions[index] then
    return
  end
  translated[index] = false
  submitted_revision[index] = revisions[index]
  table.insert(queue, {
    index = index,
    revision = revisions[index],
    text = text,
  })
  process_next()
  update_status()
end

local function collect_changes()
  local current = vim.api.nvim_buf_get_lines(natural_buf, 0, -1, false)
  local count = math.max(#previous, #current)
  for index = 1, count do
    if current[index] ~= previous[index] then
      invalidate_line(index)
    end
  end
  previous = current
end

local last_cursor_line = vim.api.nvim_win_get_cursor(natural_win)[1]
local function leave_current_line()
  local cursor = vim.api.nvim_win_get_cursor(natural_win)[1]
  if last_cursor_line ~= cursor then
    leave_line(last_cursor_line)
    last_cursor_line = cursor
  end
end

vim.api.nvim_create_autocmd({ "CursorMoved", "CursorMovedI" }, {
  buffer = natural_buf,
  callback = leave_current_line,
})

vim.api.nvim_create_autocmd({ "TextChanged", "TextChangedI" }, {
  buffer = natural_buf,
  callback = function()
    if exiting then
      return
    end
    sanitize_terminal_protocol()
    if debounce then
      debounce:stop()
      debounce:close()
    end
    debounce = vim.uv.new_timer()
    debounce:start(300, 0, vim.schedule_wrap(function()
      if not exiting then
        collect_changes()
      end
      debounce = nil
    end))
  end,
})

spinner_timer = vim.uv.new_timer()
spinner_timer:start(80, 80, vim.schedule_wrap(function()
  if
    not exiting
    and vim.api.nvim_win_is_valid(natural_win)
    and vim.api.nvim_win_is_valid(command_win)
  then
    update_status()
  end
end))

if mouse_capture_path and mouse_capture_path ~= "" then
  mouse_capture_timer = vim.uv.new_timer()
  mouse_capture_timer:start(20, 20, vim.schedule_wrap(function()
    if
      not exiting
      and vim.api.nvim_win_is_valid(natural_win)
      and vim.api.nvim_win_is_valid(command_win)
    then
      write_mouse_capture()
    end
  end))
end

local function pending_work()
  return active or #queue > 0
end

local function all_translated()
  local current = vim.api.nvim_buf_get_lines(natural_buf, 0, -1, false)
  for index, text in ipairs(current) do
    if
      not text:match("^%s*$")
      and not is_comment(text)
      and translated[index] ~= true
    then
      return false
    end
  end
  return true
end

local function shell_quote(text)
  local cleaned = text:gsub("[\r\n]+", " ")
  return "'" .. cleaned:gsub("'", "'\"'\"'") .. "'"
end

local function interleaved_script_lines()
  local natural = vim.api.nvim_buf_get_lines(natural_buf, 0, -1, false)
  local commands = command_lines()
  local lines = {}
  for index, text in ipairs(natural) do
    if not text:match("^%s*$") then
      if is_comment(text) then
        local spoken = text:gsub("^%s*#%s*", "")
        if spoken ~= "" then
          lines[#lines + 1] = "printf '%s\\n' " .. shell_quote(spoken)
        end
      else
        lines[#lines + 1] = "printf '%s\\n' " .. shell_quote(text)
        local command = commands[index] or ""
        if command ~= "" then
          lines[#lines + 1] = command
        end
      end
    end
  end
  return lines
end

local function validate_shell_script(lines)
  if vim.fn.executable("shellcheck") ~= 1 then
    return false, "shellcheck is unavailable"
  end
  local script = table.concat(lines, "\n") .. "\n"
  local errors = vim.fn.systemlist({
    "shellcheck",
    "-S",
    "style",
    "-s",
    "bash",
    "-",
  }, script)
  local rc = vim.v.shell_error
  if rc ~= 0 then
    return false, table.concat(errors, "\n")
  end
  return true, ""
end

local function save_translated()
  if pending_work() then
    vim.notify("Wait for command translations to finish.", vim.log.levels.WARN)
    return
  end
  if not all_translated() then
    vim.notify("Fix failed or stale translations before saving.", vim.log.levels.WARN)
    return
  end
  vim.ui.input({ prompt = "Save translated script to: " }, function(path)
    if not path or path == "" then
      return
    end
    local target = vim.fn.expand(path)
    local script_lines = interleaved_script_lines()
    local valid, reason = validate_shell_script(script_lines)
    if not valid then
      vim.notify(
        "ShellCheck rejected the script:\n" .. reason,
        vim.log.levels.ERROR
      )
      return
    end
    local contents = { "#!/usr/bin/env zsh" }
    vim.list_extend(contents, script_lines)
    vim.fn.writefile(contents, target)
    vim.uv.fs_chmod(target, 448)
    vim.notify("Saved " .. target)
  end)
end

local function run_translated()
  if pending_work() then
    vim.notify("Wait for command translations to finish.", vim.log.levels.WARN)
    return
  end
  if not all_translated() then
    vim.notify("Fix failed or stale translations before running.", vim.log.levels.WARN)
    return
  end
  local script_lines = interleaved_script_lines()
  local valid, reason = validate_shell_script(script_lines)
  if not valid then
    vim.notify(
      "ShellCheck rejected the script:\n" .. reason,
      vim.log.levels.ERROR
    )
    return
  end
  local choice = vim.fn.confirm(
    "Run the translated script exactly as shown?",
    "&Run\n&Cancel",
    2
  )
  if choice ~= 1 then
    return
  end
  vim.fn.writefile({ "run" }, action_path)
  vim.cmd("wall")
  vim.cmd("qa")
end

local function autopilot_translated()
  if pending_work() then
    vim.notify("Wait for command translations to finish.", vim.log.levels.WARN)
    return
  end
  if not all_translated() then
    vim.notify("Fix failed or stale translations before autopilot.", vim.log.levels.WARN)
    return
  end
  local script_lines = interleaved_script_lines()
  local valid, reason = validate_shell_script(script_lines)
  if not valid then
    vim.notify(
      "ShellCheck rejected the script:\n" .. reason,
      vim.log.levels.ERROR
    )
    return
  end
  local choice = vim.fn.confirm(
    "Run the translated script through sandboxed Crapsh autopilot?",
    "&Autopilot\n&Cancel",
    2
  )
  if choice ~= 1 then
    return
  end
  vim.fn.writefile({ "autopilot" }, action_path)
  vim.cmd("wall")
  vim.cmd("qa")
end

vim.keymap.set({ "n", "i" }, "<C-s>", save_translated, {
  buffer = natural_buf,
  desc = "Save translated shell script",
})
vim.keymap.set({ "n", "i" }, "<F2>", run_translated, {
  buffer = natural_buf,
  desc = "Approve and run translated shell script",
})
vim.keymap.set({ "n", "i" }, "<F3>", autopilot_translated, {
  buffer = natural_buf,
  desc = "Run translated script through sandboxed autopilot",
})
vim.keymap.set("n", "<leader>pc", "<cmd>qa!<cr>", {
  buffer = natural_buf,
  desc = "Cancel crapsh plan",
})

if
  vim.env.CRAPSH_PLAN_HEADLESS_TEST == "1"
  and vim.env.CRAPSH_PLAN_HEADLESS_MOUSE_TEST ~= "1"
then
  local quit_timer = vim.uv.new_timer()
  quit_timer:start(50, 50, vim.schedule_wrap(function()
    if not pending_work() and all_translated() then
      quit_timer:stop()
      quit_timer:close()
      spinner_timer:stop()
      spinner_timer:close()
      if mouse_capture_timer then
        mouse_capture_timer:stop()
        mouse_capture_timer:close()
      end
      vim.cmd("qa!")
    end
  end))
end

if vim.env.CRAPSH_PLAN_HEADLESS_MOUSE_TEST == "1" then
  local lines = vim.api.nvim_buf_get_lines(natural_buf, 0, -1, false)
  lines[1] = (lines[1] or "")
    .. "\27[<35;10;5M"
    .. "\27[15;1~"
    .. "\27OP"
    .. "\27]52;c;ZGF0YQ==\7"
  vim.api.nvim_buf_set_lines(natural_buf, 0, -1, false, lines)
  sanitize_terminal_protocol()
  vim.cmd("silent! wall")
  write_mouse_capture()
  spinner_timer:stop()
  spinner_timer:close()
  if mouse_capture_timer then
    mouse_capture_timer:stop()
    mouse_capture_timer:close()
  end
  os.exit(0)
end

for index, text in ipairs(previous) do
  revisions[index] = 0
  submitted_revision[index] = -1
  if text:match("^%s*$") then
    translated[index] = true
    set_command(index, "")
  elseif is_comment(text) then
    translated[index] = true
    set_command(index, text)
  else
    translated[index] = false
    set_command(index, "")
  end
end
if pipe_seed then
  vim.schedule(function()
    if exiting then
      return
    end
    for index, text in ipairs(previous) do
      if not text:match("^%s*$") and not is_comment(text) then
        leave_line(index)
      end
    end
  end)
end
last_cursor_line = vim.api.nvim_win_get_cursor(natural_win)[1]

update_status()
