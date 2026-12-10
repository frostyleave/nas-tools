/**
 * 公共变量区
 */

// 种子上传控件
let TorrentDropZone;

// 进度刷新EventSource
let ProgressES;
// 流式连接票据申请序号：关闭连接后丢弃仍在路上的异步申请
let ProgressTicketSeq = 0;
let LoggingTicketSeq = 0;
// 日志来源筛选时关掉之前的刷新日志计时器
let LoggingSource = "";
// 日志EventSource
let LoggingES;
// 待渲染的日志: 同一帧内合并成一次 DOM 操作, 避免逐条 append 导致日志滞后于结果
let PendingLogRows = [];
let LoggingFlushTimer = null;
// 日志表格最多保留的行数, 防止长时间运行后 DOM 过大
const LOGGING_MAX_ROWS = 1000;
// 消息WebSocket
let MessageWS;
// 消息连接票据申请序号：关闭窗口后丢弃仍在路上的异步申请
let MessageTicketSeq = 0;
// 当前协议
let WSProtocol = "ws://";
if (window.location.protocol === "https:") {
  WSProtocol = "wss://"
}
// 页面切换时统一关闭 EventSource / WebSocket（无法使用 AbortController）
if (window.PageStreamManager) {
  PageStreamManager.registerCleanup(stopLogging);
  PageStreamManager.registerCleanup(stopProgress);
  PageStreamManager.registerCleanup(stopMessage);
}
// 页面加载的时间
let PageLoadedTime = new Date();
// 基础索引配置ID（站点匹配不到索引器时兜底，禁止修改）
const BASE_INDEXER_ID = "_nexus_";

// HTML 文本转义：用于把外部数据拼进 innerHTML
function escape_html(value) {
  return String(value === undefined || value === null ? '' : value)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

// 内联事件参数转义：用于双引号属性内、再包一层单引号 JS 字符串的场景
function escape_js_arg(value) {
  return String(value === undefined || value === null ? '' : value)
    .replace(/\\/g, '\\\\')
    .replace(/'/g, "\\'")
    .replace(/\r?\n/g, ' ')
    .replace(/&/g, '&amp;')
    .replace(/"/g, '&quot;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;');
}


/**
 * 公共函数区
 */

// 发起搜索任务并跳转到搜索结果页
function start_media_search(api, param, title) {

  // 显示弹窗
  show_progress_modal("正在搜索 " + title + " ...", "search")
  // 发起请求
  axios_post(api, param, function(ret) {

    // 请求失败
    if (ret.code != 0) {
      hide_progress_modal();
      show_fail_modal(ret.msg);
      return;
    }
    // 刷新进度
    show_progress_info(ret.task_id, function(resultData) {

        // 没有搜索到内容, 不跳转
        if (resultData && resultData.result == 0) {
          show_fail_modal('未搜索到任何资源');
          return;
        }
        navmenu('search', { s: title });

      });

  }, false); // 已有进度弹窗，不显示全局加载遮罩

}

// 搜索
function media_search(tmdbid, title, type) {
  const param = { "tmdbid": tmdbid, "search_word": title, "media_type": type };
  start_media_search('/search', param, title);
}

// 按订阅配置搜索
function media_search_rss(rssid, mtype, title) {
  const param = { "rssid": rssid, "mtype": mtype };
  start_media_search('/search_rss', param, title);
}

// 显示全局加载蒙版
function show_wait_modal(blur) {
  if (blur) {
    $('#modal-wait').addClass('modal-blur');
  } else {
    $('#modal-wait').removeClass('modal-blur');
  }
  $("#modal-wait").modal("show");
  // 确保等待动画盖在其他已打开的弹窗之上
  raise_modal_above_others($("#modal-wait"));
}

// 关闭全局加载蒙版
function hide_wait_modal() {
  $("#modal-wait").modal("hide");
}

// 停止日志服务
// clear=false 时保留已经收到的日志内容
function stopLogging(clear = true) {
  LoggingTicketSeq++;
  if (LoggingES) {
    LoggingES.close();
    LoggingES = undefined;
  }
  if (LoggingFlushTimer) {
    cancelAnimationFrame(LoggingFlushTimer);
    LoggingFlushTimer = null;
  }
  if (clear) {
    PendingLogRows = [];
    $("#logging_content").empty();
  } else {
    // 关闭前把已收到的日志一次性写完, 避免最后一批被丢弃
    flush_logging();
  }
}

// 连接日志服务
function start_logging() {
  stopLogging();
  const seq = LoggingTicketSeq;
  window.authManager.requestStreamTicket().then(function (ticket) {
    // 申请期间连接已被关闭
    if (seq !== LoggingTicketSeq || !ticket) {
      return;
    }
    const es = new EventSource(`stream-logging?source=${LoggingSource}&ticket=${encodeURIComponent(ticket)}`);
    LoggingES = es;
    es.onmessage = function (event) {
      render_logging(JSON.parse(event.data))
    };
    es.onerror = function (event) {
      console.log("日志服务连接错误:", event);
      // 一次性票据不能用于浏览器自动重连，关闭后重新申请
      setTimeout(function () {
        // 只处理当前连接的错误，避免旧定时器关掉重连成功的新连接
        if (LoggingES === es) {
          es.close();
          LoggingES = undefined;
          start_logging();
        }
      }, 3000);
    };
  });
}

// 刷新日志: 支持单条或批量(服务端一次 SSE 事件可能携带多条)
function render_logging(logData) {
  if (!logData) {
    return;
  }
  if ($("#modal-logging").is(":hidden")) {
    stopLogging();
    return;
  }
  const records = Array.isArray(logData) ? logData : [logData];
  for (const record of records) {
    if (record) {
      PendingLogRows.push(record);
    }
  }
  if (PendingLogRows.length && !LoggingFlushTimer) {
    // 同一帧内到达的日志合并成一次 DOM 操作 + 一次滚动
    LoggingFlushTimer = requestAnimationFrame(function () {
      LoggingFlushTimer = null;
      flush_logging();
    });
  }
}

// 生成单条日志的表格行
function build_logging_row(logData) {
  let tdstyle = "padding-top: 0.5rem; padding-bottom: 0.5rem";

  // 日志内容来自外部，先转义再拼接，避免其中的标签/引号注入页面
  let text = escape_html(logData.text || "");
  const source = escape_html(logData.source);
  const time = escape_html(logData.time);
  const level = logData.level;

  let tcolor = '';
  let bgcolor = '';
  let tstyle = '-webkit-line-clamp:4; display: -webkit-box; -webkit-box-orient:vertical; overflow:hidden; text-overflow: ellipsis;';
  if (level === "WARN") {
    tcolor = "text-warning";
    bgcolor = "bg-warning";
  } else if (level === "ERROR") {
    tcolor = "text-danger";
    bgcolor = "bg-danger";
  } else if (source === "System") {
    tcolor = "text-info";
    bgcolor = "bg-info";
  } else {
    tcolor = "text";
  }
  if (["Rmt", "Plugin"].includes(source) && text.includes(" 到 ")) {
    tstyle = `${tstyle} white-space: pre;`
    text = text.replace(/\s到\s/, "\n=> ")
  }
  if (text.includes("http") || text.includes("magnet")) {
    tstyle = `${tstyle} word-break: break-all;`
    // 仅识别 http(s) 与 magnet 链接，转义后的内容拼进属性不会有闭合风险
    text = text.replace(/：((?:https?:\/\/|magnet:\?)[^\s<]+)/g,
      (match, url) => `：<a href="${url}" target="_blank" rel="noopener noreferrer">${url}</a>`)
  }

  return `<tr>
                <td style="${tdstyle}"><span class="${tcolor}">${time}</span></td>
                <td style="${tdstyle}"><span class="badge ${bgcolor}">${source}</span></td>
                <td style="${tdstyle}"><span class="${tcolor}" style="${tstyle}" title="${text}">${text}</span></td>
                </tr>`;
}

// 把缓冲的日志一次性写入表格
function flush_logging() {
  if (!PendingLogRows.length) {
    return;
  }
  const records = PendingLogRows;
  PendingLogRows = [];

  let logging_table_obj = $("#logging_table");
  let bool_ToScrolTop = (logging_table_obj.scrollTop() + logging_table_obj.prop("offsetHeight")) >= logging_table_obj.prop("scrollHeight");
  let logging_content = $("#logging_content");
  // 只有占位行时才需要判断, 避免每批都扫描整张表
  if (logging_content.children().length === 1 && logging_content.text().indexOf("刷新中...") !== -1) {
    logging_content.empty();
  }
  logging_content.append(records.map(build_logging_row).join(""));

  // 限制表格行数, 避免长时间运行后 DOM 越来越大
  const row_count = logging_content.children().length;
  if (row_count > LOGGING_MAX_ROWS) {
    logging_content.children().slice(0, row_count - LOGGING_MAX_ROWS).remove();
  }

  if (bool_ToScrolTop) {
    logging_table_obj.scrollTop(logging_table_obj.prop("scrollHeight"));
  }
}

// 暂停实时日志
function pause_logging() {
  let btn = $("#logging_stop_btn")
  if (btn.text() === "开始") {
    btn.text("暂停")
    start_logging()
  } else {
    btn.text("开始");
    stopLogging();
  }
}

// 显示消息中心
function show_message_modal() {
  $('#messageCenterModal').modal('show');
}

// 显示实时日志
function show_logging_modal() {
  // 显示窗口
  $("#logging_stop_btn").text("暂停");
  $('#modal-logging').modal('show');
  // 当模态框完全显示后，再连接日志服务
  $('#modal-logging').one('shown.bs.modal', function() {
    start_logging();
  });
  
}

// 日志来源筛选
function logger_select(source) {
  LoggingSource = source
  if (LoggingSource === "All") {
    LoggingSource = "";
  }
  let logtype = `刷新中...`;
  if (LoggingSource) {
    logtype = `【${LoggingSource}】刷新中...`;
  }
  $("#logging_content").html(`<tr><td colspan="3" class="text-center">${logtype}</td></tr>`);
  // 只在日志弹窗已经打开时立即重连；否则等 shown.bs.modal 统一启动，
  // 避免同一个弹窗建立两次 SSE 连接、重复回放日志
  if ($("#modal-logging").is(":visible")) {
    start_logging();
  }
}

// 停止消息服务
function stopMessage() {
  MessageTicketSeq++;
  if (MessageWS) {
    MessageWS.close();
    MessageWS = undefined;
  }
}

// 消息服务地址：WebSocket 无法设置请求头，使用一次性票据
function message_ws_url(ticket) {
  return `${WSProtocol}${window.location.host}/message?ticket=${encodeURIComponent(ticket)}`;
}

// 连接消息服务
function connectMessage() {
  stopMessage();
  const seq = MessageTicketSeq;
  window.authManager.requestStreamTicket().then(function (ticket) {
    // 申请期间消息中心已关闭
    if (seq !== MessageTicketSeq || !ticket) {
      return;
    }
    const ws = new ReconnectingWebSocket(message_ws_url(ticket));
    MessageWS = ws;
    ws.onmessage = function (event) {
      render_message(JSON.parse(event.data))
    };
    ws.onopen = function (event) {
      get_message('');
    };
    ws.onerror = function (event) {
      // 交由 ReconnectingWebSocket 自动重连，实例必须保留
      console.warn('消息服务连接异常，等待自动重连');
    };
    ws.onclose = function (event) {
      // 一次性票据已被握手消费，断线重连前重新申请
      if (MessageWS !== ws) {
        return;
      }
      window.authManager.requestStreamTicket().then(function (new_ticket) {
        if (new_ticket && MessageWS === ws) {
          ws.url = message_ws_url(new_ticket);
        }
      });
    };
  });
}

// 刷新消息中心
function render_message(ret) {
  let lst_time = ret.lst_time;
  const msgs = ret.message;
  if (msgs) {
    for (let msg of msgs) {
      // 消息UI
      let html_text = `<div class="list-group-item">
            <div class="row align-items-center">
              <div class="col-auto">
                <span class="avatar">NT</span>
              </div>
              <div class="col text-truncate">
                <span class="text-wrap">${msg.title}</span>
                <div class="d-block text-muted text-truncate mt-n1 text-wrap">${msg.content}</div>
                <div class="d-block text-muted text-truncate mt-n1 text-wrap">${msg.time}</div>
              </div>
            </div>
          </div>`;
      $("#system-messages").prepend(html_text);
      // 滚动到顶部
      $(".offcanvas-body").animate({ scrollTop: 0 }, 300);
      // 浏览器消息提醒
      if (!$("#offcanvasEnd").is(":hidden")) {
        // 判断消息时间是否大于页面打开时间
        let message_time = new Date(msg.time.replace(/-/g, '/'));
        if (message_time > PageLoadedTime) {
          browserNotification(msg.title, msg.content);
        }
      }
    }
  }
  // 下一次处理
  if (lst_time) {
    setTimeout(function () { get_message(lst_time); }, 3000);
  } else if (msgs) {
    setTimeout(function () { get_message(''); }, 3000);
  }
}

//发送拉取消息的请求
function get_message(lst_time) {
  if (!MessageWS) {
    return;
  }
  MessageWS.send(JSON.stringify({ "lst_time": lst_time }));
}

//检查系统是否在线
let systemOnlineCheckCount = 0;
// 重启前记录的进程标识，用于确认服务已经换成新进程
let systemBootId = null;

// 查询当前服务进程标识，失败时返回 null
function fetch_system_boot_id() {
  const controller = new AbortController();
  const timeoutId = setTimeout(() => controller.abort(), 3000);
  return fetch(`do?random=${Math.random()}`, {
    method: 'POST',
    headers: Object.assign({ 'Content-Type': 'application/json' }, window.authManager.authHeaders()),
    body: JSON.stringify({ cmd: 'get_jobs', data: {} }),
    credentials: 'same-origin',
    cache: 'no-store',
    signal: controller.signal
  }).then((response) => {
    clearTimeout(timeoutId);
    return response.ok ? response.json() : null;
  }).then((ret) => (ret && ret.boot_id) || null)
    .catch(() => {
      clearTimeout(timeoutId);
      return null;
    });
}

function check_system_online() {
  if (systemOnlineCheckCount >= 60) {
    hide_wait_modal();
    show_fail_modal("系统重启超时，请手动刷新页面");
    return;
  }

  systemOnlineCheckCount++;

  const controller = new AbortController();
  const timeoutId = setTimeout(() => controller.abort(), 3000);

  fetch(`do?random=${Math.random()}`, {
    method: 'POST',
    headers: Object.assign({ 'Content-Type': 'application/json' }, window.authManager.authHeaders()),
    body: JSON.stringify({ cmd: 'get_jobs', data: {} }),
    credentials: 'same-origin',
    cache: 'no-store',
    signal: controller.signal
  }).then((response) => {
    clearTimeout(timeoutId);

    // 401 说明 Web 服务已经起来，只是登录状态失效
    if (response.status === 401) {
      show_success_modal("已重启", () => window.location.reload(true));
      return;
    }
    if (!response.ok) {
      throw new Error('HTTP ' + response.status);
    }

    return response.json().then((ret) => {
      // 没能记录旧进程标识时无法比对，按服务已恢复处理
      if (!systemBootId || (ret && ret.boot_id && ret.boot_id !== systemBootId)) {
        show_success_modal("已重启", () => window.location.reload(true));
        return;
      }
      // 还是重启前的进程，继续等待
      throw new Error('旧进程仍在运行');
    });
  }).catch(() => {
    clearTimeout(timeoutId);
    setTimeout(check_system_online, 2000);
  });
}

// 记录当前进程标识并请求重启，随后轮询直到新进程上线
function restart_system_and_wait() {
  systemOnlineCheckCount = 0;
  systemBootId = null;
  fetch_system_boot_id().then((boot_id) => {
    systemBootId = boot_id;
    axios_post("/sys/restart", {}, function () {}, false);
    show_wait_modal(true);
    setTimeout(check_system_online, 5000);
  });
}

//注销
function logout() {
  axios_post("/auth/logout", {}, function (ret) {
    authManager.logout();
  });
}

//显示修改密码弹窗
function show_change_password_modal() {
  $("#change_old_password, #change_new_password, #change_confirm_password").val("");
  $("#modal-change-password").modal("show");
}

//提交修改密码
function change_password() {
  const oldPassword = $("#change_old_password").val();
  const newPassword = $("#change_new_password").val();
  const confirmPassword = $("#change_confirm_password").val();

  if (!oldPassword || !newPassword) {
    show_fail_modal("原密码和新密码不能为空");
    return;
  }
  if (newPassword !== confirmPassword) {
    show_fail_modal("两次输入的新密码不一致");
    return;
  }
  if (oldPassword === newPassword) {
    show_fail_modal("新密码不能与原密码相同");
    return;
  }

  axios_post_do("change_password", {
    old_password: oldPassword,
    new_password: newPassword
  }, function (ret) {
    if (ret && ret.code === 0) {
      $("#modal-change-password").modal("hide");
      show_success_modal("密码修改成功");
    } else {
      show_fail_modal((ret && ret.msg) || "密码修改失败");
    }
  });
}

$(document).on("click", "#change_password_btn", change_password);

//重启
function restart() {
  show_confirm_modal("立即重启系统？", restart_system_and_wait);
}

// 显示配置不完整提示
function showInitAlertModal() {
  GlobalModalAbort = false;
  show_fail_modal("请先配置TMDB API Key，并修改登录密码！", function () {
    GlobalModalAbort = true;
    navmenu('basic');
  });
}

// 停止刷新进度条
function stopProgress() {
  ProgressTicketSeq++;
  if (ProgressES) {
    ProgressES.close();
    ProgressES = undefined;
  }
}

// 展示进度条
function show_progress_info(task_id, callback) {
  stopProgress();
  const seq = ProgressTicketSeq;
  window.authManager.requestStreamTicket().then(function (ticket) {
    // 申请期间进度条已关闭
    if (seq !== ProgressTicketSeq) {
      return;
    }
    if (!ticket) {
      show_fail_modal('任务进度查询失败');
      return;
    }
    ProgressES = new EventSource(`sse-progress?task_id=${task_id}&ticket=${encodeURIComponent(ticket)}`);
    ProgressES.onmessage = function (event) {
      render_progress(JSON.parse(event.data), callback)
    };
    ProgressES.onerror = function () {
      // 一次性票据不能用于浏览器自动重连，关闭后重新申请
      if (!ProgressES) {
        return;
      }
      ProgressES.close();
      ProgressES = undefined;
      const retry_seq = ProgressTicketSeq;
      setTimeout(function () {
        if (retry_seq === ProgressTicketSeq && !ProgressES) {
          show_progress_info(task_id, callback);
        }
      }, 3000);
    };
  });
}


// 渲染进度条
function render_progress(ret, callback) {

  if (ret.code === 0) {

    if (ret.value <= 100) {
      $("#modal_process_bar").css("width", ret.value + "%").attr("aria-valuenow", ret.value);
      $("#modal_process_text").text(ret.text);
    }

    if (ret.value === 100 && ret.status == 'finish' && callback) {
      stopProgress();
      // 延迟调用
      setTimeout(() => {
        hide_progress_modal();
        callback(ret);
      }, 200);
    }

  } else {
    stopProgress();
    show_fail_modal('任务进度查询失败');
  }

}

// 显示全局进度框
function show_progress_modal(title) {
  
  if (title) {
    $("#modal_process_title").text(title);
  } else {
    $("#modal_process_title").hide();
  }
  $("#modal_process_bar").css("width", "0%").attr("aria-valuenow", 0);
  $("#modal_process_text").text("请稍候...");
  $("#modal-process").modal("show");

}

// 关闭全局进度框
function hide_progress_modal() {
  $("#modal-process").modal("hide");
  stopProgress();
}

// 显示确认提示框
function show_confirm_modal(title, func, auto_close=true) {

  $("#system_confirm_message").text(title);

  var $modal = $("#system-confirm-modal");
  $("#system_confirm_btn").off('click').one('click', function () {
    if (auto_close) {
      $modal.modal('hide'); // 隐藏确认提示框
    }
    func && func();
  });

  raise_modal_above_others($modal);
  $modal.modal('show');

}

// 显示询问提示框
function show_ask_modal(message, func, title = '询问', auto_close=true) {
  $("#system_ask_title").text(title);
  $("#system_ask_message").text(message);

  var $modal = $("#system-ask-modal");
  $("#system_ask_btn").off('click').one('click', function () {
    if (auto_close) {
      $modal.modal('hide'); // 隐藏询问提示框
    }
    func && func();
  });

  raise_modal_above_others($modal);
  $modal.modal('show');

}

// 显示成功提示
function show_success_modal(title, func) {
  $("#system_success_message").text(title);
  if (func) {
    $("#system_success_modal_btn").unbind('click').click(func);
  } else {
    $("#system_success_modal_btn").unbind('click');
  }
  var $modal = $("#system-success-modal");
  raise_modal_above_others($modal);
  $modal.modal("show");
}

// 显示失败提示
function show_fail_modal(title, func) {
  $("#system_fail_message").text(title);
  if (func) {
    $("#system_fail_modal_btn").unbind('click').click(func);
  } else {
    $("#system_fail_modal_btn").unbind('click');
  }
  var $modal = $("#system-fail-modal");
  raise_modal_above_others($modal);
  $modal.modal("show");
}

// 显示警告提示
function show_warning_modal(title, func) {
  $("#system_warning_message").text(title);
  if (func) {
    $("#system_warning_modal_btn").unbind('click').click(func);
  } else {
    $("#system_warning_modal_btn").unbind('click');
  }
  var $modal = $("#system-warning-modal");
  raise_modal_above_others($modal);
  $modal.modal("show");
}

// 显示轻提示（Tabler Toast），不阻塞操作
function show_toast(message, type = "success") {
  let $container = $("#toast-container");
  if ($container.length === 0) {
    $container = $('<div id="toast-container" class="toast-container position-fixed top-50 start-50 translate-middle p-3"></div>');
    $("body").append($container);
  }

  const icons = {
    success: "ti-circle-check text-success",
    error: "ti-alert-circle text-danger",
    warning: "ti-alert-triangle text-warning",
    info: "ti-info-circle text-blue"
  };

  const $toast = $('<div class="toast" role="alert" aria-live="assertive" aria-atomic="true"></div>');
  const $body = $('<div class="toast-body d-flex align-items-center gap-2"></div>');
  $body.append($('<i class="ti fs-2"></i>').addClass(icons[type] || icons.info));
  $body.append($('<span class="flex-fill"></span>').text(message || ""));
  $body.append('<button type="button" class="btn-close ms-2" data-bs-dismiss="toast" aria-label="关闭"></button>');
  $toast.append($body);
  $container.append($toast);

  $toast.on("hidden.bs.toast", function () {
    $toast.remove();
    if ($container.children().length === 0) {
      $container.remove();
    }
  });
  $toast.toast({ delay: 2500 });
  $toast.toast("show");
}

//隐藏媒体详情
function hide_mediainfo_modal() {
  $("#system-media-modal").modal("hide");
}

//新增订阅
function add_rss_media(name, year, type, mediaid, page, season, func) {
  hide_mediainfo_modal();
  let data = {
    "name": name,
    "type": type,
    "year": year,
    "mediaid": mediaid,
    "page": page,
    "season": season
  };
  axios_post_do("add_rss_media", data, function (ret) {
    if (ret.code === 0) {
      if (ret.page) {
        navmenu(ret.page);
      } else {
        if (func) {
          func();
        }
        show_rss_success_modal(ret.rssid, type, name + " 添加订阅成功！")
      }
    } else {
      show_fail_modal(`${ret.name} 添加订阅失败：${ret.msg}！`);
    }
  });
}

// 取消订阅
function remove_rss_media(name, year, type, rssid, page, tmdbid, func) {
  hide_mediainfo_modal();
  let data = { "name": name, "type": type, "year": year, "rssid": rssid, "page": page, "tmdbid": tmdbid };
  axios_post_do("remove_rss_media", data, function (ret) {
    if (func) {
      func();
    } else if (ret.page) {
      window_history_refresh();
    } else {
      show_success_modal(ret.name + " 已从订阅中移除！");
    }
  });
}

// 刷新订阅
function refresh_rss_media(type, rssid, page) {
  hide_mediainfo_modal();
  axios_post_do("refresh_rss", { "type": type, "rssid": rssid, "page": page }, function (ret) {
    if (ret.code !== 0) {
      show_fail_modal(ret.msg || "刷新订阅失败");
    } else if (ret.page) {
      window_history_refresh();
    }
  });
}

// 显示订阅季选择框
function show_rss_seasons_modal(name, year, mediaid, seasons, trigger_card_id, default_setting) {
  let system_rss_seasons_content = "";
  for (let season of seasons) {
    system_rss_seasons_content += `<label class="form-selectgroup-item">
                                    <input type="checkbox" name="system_rss_season" value="${season.num}" class="form-selectgroup-input">
                                    <span class="form-selectgroup-label">${season.text}</span>
                                   </label>`;
  }
  $("#system_rss_seasons_group").empty().append(system_rss_seasons_content)
  $("#system_rss_seasons_btn").unbind('click').click(function () {
    $("#system-rss-seasons").modal('hide');
    let rss_seasons = select_GetSelectedVAL("system_rss_season");
    if (rss_seasons.length > 0) {
      show_add_rss_media_modal('TV', mediaid, name, year, rss_seasons, trigger_card_id, default_setting);
    }
  });
  $("#system-rss-seasons").modal('show');
}

//搜索
function search_mediainfo_media(tmdbid, title, typestr) {
  hide_mediainfo_modal();
  media_search(tmdbid, title, typestr);
}

// 洗版与枪版尝鲜互斥
function sync_rss_edition_mutex() {
  const over_edition = $("#over_edition").prop("checked");
  const tc_cam = $("#tc_cam").prop("checked");
  if (over_edition) {
    $("#tc_cam").prop("checked", false);
  } else if (tc_cam) {
    $("#over_edition").prop("checked", false);
  }
  $("#tc_cam").prop("disabled", over_edition);
  $("#over_edition").prop("disabled", tc_cam && !over_edition);
}

// 新增订阅
function add_rss_manual() {

  const rssid = $("#rss_id").val();
  const is_edit = !!rssid;
  const mtype = $("#rss_type").val();
  const name = $("#rss_name").val();
  const year = $("#rss_year").val();
  const keyword = $("#rss_keyword").val();
  const season = $("#rss_season").val();
  const mediaid = $("#rss_tmdbid").val();
  const over_edition = $("#over_edition").prop("checked");
  const tc_cam = $("#tc_cam").prop("checked");
  const filter_restype = $("#rss_restype").val();
  const filter_pix = $("#rss_pix").val();
  const filter_team = $("#rss_team").val();
  const filter_rule = $("#rss_rule").val();
  const filter_include = $("#rss_include").val();
  const filter_exclude = $("#rss_exclude").val();
  const save_path = get_savepath("rss_save_path", "rss_save_path_manual");
  const download_setting = $("#rss_download_setting").val();
  const total_ep = $("#rss_total_ep").val();
  const current_ep = $("#rss_current_ep").val();
  
  if (!name) {
    $("#rss_name").addClass("is-invalid");
    return;
  } else {
    $("#rss_name").removeClass("is-invalid");
  }
  if (year && isNaN(year)) {
    $("#rss_year").addClass("is-invalid");
    return;
  } else {
    $("#rss_year").removeClass("is-invalid");
  }
  if (!season && (mtype == "TV" || mtype == "电视剧")) {
    $("#rss_season").addClass("is-invalid");
    return;
  } else {
    $("#rss_season").removeClass("is-invalid");
  }

  if (total_ep && isNaN(total_ep)) {
    $("#rss_total_ep").addClass("is-invalid");
    return;
  } else {
    $("#rss_total_ep").removeClass("is-invalid");
  }
  if (current_ep && isNaN(current_ep)) {
    $("#rss_current_ep").addClass("is-invalid");
    return;
  } else {
    $("#rss_current_ep").removeClass("is-invalid");
  }
  // 订阅站点、搜索站点：允许任意一个为空，但不能同时为空
  const rss_sites = select_GetSelectedVAL("rss_sites");
  const search_sites = select_GetSelectedVAL("search_sites");
  if (rss_sites.length === 0 && search_sites.length === 0) {
    show_fail_modal("订阅站点和搜索站点不能同时为空，请至少选择一项！");
    return;
  }
  // 本次订阅设置（仅随新增请求提交，不再写入localStorage）
  const rss_setting = {
    "filter_restype": filter_restype,
    "filter_pix": filter_pix,
    "filter_team": filter_team,
    "filter_rule": filter_rule,
    "filter_include": filter_include,
    "filter_exclude": filter_exclude,
    "save_path": save_path,
    "download_setting": download_setting,
    "rss_sites": rss_sites,
    "search_sites": search_sites
  };
  const data = {
    ...{
      "type": mtype,
      "name": name,
      "year": year,
      "season": season,
      "mediaid": mediaid,
      "over_edition": over_edition,
      "tc_cam": tc_cam,
      "total_ep": total_ep,
      "current_ep": current_ep,
      "rssid": rssid,
      "keyword": keyword,
      "in_form": "manual"
    }, ...rss_setting
  };
  $("#modal-manual-rss").modal("hide");
  axios_post_do("add_rss_media", data, function (ret) {
    if (ret.code === 0) {
      if (is_edit) {
        // 编辑订阅后仅局部刷新卡片，找不到卡片时才刷新当前菜单
        const card_type = (mtype === "MOV" || mtype === "电影") ? "MOV" : "TV";
        const card_updated = CurrentPageUri === "rss" && ret.data
          && typeof apply_rss_item_update === "function"
          && apply_rss_item_update(ret.rssid, card_type, ret.data);
        if (!card_updated) {
          window_history_refresh();
        }
      } else if (CurrentPageUri.startsWith("tv_rss") || CurrentPageUri.startsWith("movie_rss")) {
        window_history_refresh();
      } else {
        show_rss_success_modal(ret.rssid, mtype, name + " 添加订阅成功！");
      }
      var trigger_card_id = $('#trigger_card_id').val();
      if (trigger_card_id) {
        const card = document.getElementById(trigger_card_id);
        if (card) {
            card.setAttribute('card-fav', 1);
        }
      }
    } else {
      if (CurrentPageUri.startsWith("tv_rss") || CurrentPageUri.startsWith("movie_rss")) {
        show_fail_modal(`${ret.name} 订阅失败：${ret.msg}！`, function () {
          $("#modal-manual-rss").modal("show");
        });
      } else {
        show_fail_modal(`${ret.name} 订阅失败：${ret.msg}！`);
      }
    }
  });
}

function convert_mediaid(tmdbid) {
  if (typeof(tmdbid) === "number") {
    tmdbid = tmdbid + "";
  }
  return tmdbid
}


// 订阅按钮被点击时
function rss_love_click(event, title, year, media_type, tmdb_id, fav, remove_func, add_func) {

  var trigger_card_id = '';
  if (event) {
    event.stopPropagation();
    trigger_card_id = event.currentTarget.closest('normal-card, poster-card')?.id
  }

  // 取消订阅
  if (fav == "1"){
    show_ask_modal("是否确定将 " + title + " 从订阅中移除？", function () {
      remove_rss_media(title, year, media_type, "", "", tmdb_id, remove_func);
    });
    return;
  }
  
  // 添加订阅
  show_ask_modal("是否确定订阅： " + title + "？", function () {
    const mediaid = convert_mediaid(tmdb_id); // 转字符串
    // 电影订阅：先取电影默认设置，弹窗打开时直接回填
    if (media_type == "MOV" || media_type == "电影") {
      axios_post_do("get_default_rss_setting", { mtype: "MOV" }, function (ret) {
        show_add_rss_media_modal('MOV', mediaid, title, year, '', trigger_card_id,
          (ret && ret.code === 0 && ret.data) ? ret.data : null);
      }).catch(function () {
        // 默认设置获取失败时仍然打开弹窗，由弹窗自行请求
        show_add_rss_media_modal('MOV', mediaid, title, year, '', trigger_card_id);
      });
      return;
    }
    // 剧集订阅：查询季，接口同时返回电视剧默认设置
    axios_post_do("get_tvseason_list", {tmdbid: mediaid, title: title}, function (ret) {
      const default_setting = ret.default_setting;
      if (ret.seasons.length === 1) {
        show_add_rss_media_modal('TV', mediaid, title, year, ret.seasons[0].num, trigger_card_id,
          default_setting);
      } else if (ret.seasons.length > 1) {
        show_rss_seasons_modal(title, year, mediaid, ret.seasons, trigger_card_id, default_setting);
      } else {
        show_fail_modal(title + " 添加RSS订阅失败：未查询到季信息！");
      }
    });
  });

}

// 取消订阅
function remove_rss_manual(type, name, year, rssid) {
  $("#modal-manual-rss").modal('hide');
  let page;
  if (CurrentPageUri.startsWith("tv_rss")) {
    page = "tv_rss";
  } else if (CurrentPageUri.startsWith("movie_rss")) {
    page = "movie_rss";
  } else {
    page = undefined
  }
  remove_rss_media(name, year, type, rssid, page);
}

// 新增订阅
function show_add_rss_media_modal(mtype, tmdbid, rss_name, rss_year, rss_season='', trigger_card_id='', default_setting) {

  // 绑定触发卡片id
  $("#trigger_card_id").val(trigger_card_id || '');

  // 刷新下拉框，站点列表渲染完成后才能回显选中的站点
  const sites_ready = refresh_rss_download_setting_dirs();

  // 界面初始化
  $("#rss_id").val("");
  $("#rss_modal_title").text("新增订阅-" + (mtype === "TV" ? "电视剧" : "电影"));
  $("#rss_name").val(rss_name || '').attr("readonly", false);
  $("#rss_year").val(rss_year || '').attr("readonly", false);
  $("#rss_keyword").val("");
  $("#rss_tmdbid").val(tmdbid || '');
  $("#over_edition").prop("checked", false);
  $("#tc_cam").prop("checked", false);
  $("#rss_tc_cam_div").toggle(mtype === "MOV");
  $("#rss_season").val("");
  $("#rss_total_ep").val("");
  $("#rss_current_ep").val("");
  sync_rss_edition_mutex();

  if (mtype === "TV") {
    $("#rss_type").val("TV");
    $("#rss_tv_season_div").show();
    // 季（0 为特别篇，不能用真假值判断；多选时取第一个）
    if (Array.isArray(rss_season)) {
      rss_season = rss_season.length > 0 ? rss_season[0] : '';
    }
    if (rss_season !== '' && rss_season !== null && rss_season !== undefined) {
      $("#rss_season").val(parseInt(String(rss_season).replace("S", "")));
    }
  } else if (mtype === "MOV") {
    $("#rss_type").val("MOV");
    $("#rss_tv_season_div").hide();
  }

  // 回填默认订阅设置
  const apply_default_setting = function (rss_setting) {
    // 请求返回前用户可能已打开其他类型的新增弹窗，避免错填
    if ($("#rss_type").val() !== mtype) {
      return;
    }
    if (rss_setting) {
      $("#rss_restype").val(rss_setting.restype || '');
      $("#rss_pix").val(rss_setting.pix || '');
      $("#rss_team").val(rss_setting.team || '');
      $("#rss_rule").val(rss_setting.rule || '');
      $("#rss_include").val(rss_setting.include || '');
      $("#rss_exclude").val(rss_setting.exclude || '');
      $("#rss_download_setting").val(rss_setting.download_setting || '');
      $("#over_edition").prop("checked", String(rss_setting.over_edition) === "1");
      sync_rss_edition_mutex();
      refresh_savepath_select('rss_save_path', false, rss_setting.download_setting || '');
      check_manual_input_path("rss_save_path", "rss_save_path_manual", "");
      // 空列表表示不启用该渠道，按实际选中的站点回显
      sites_ready.then(function () {
        select_SelectPart(rss_setting.search_sites || [], 'search_sites');
        select_SelectPart(rss_setting.rss_sites || [], 'rss_sites');
      });
    } else {
      $("#rss_restype").val('');
      $("#rss_pix").val('');
      $("#rss_team").val('');
      $("#rss_rule").val('');
      $("#rss_include").val('');
      $("#rss_exclude").val('');
      $("#rss_save_path").val('');
      $("#rss_save_path_manual").val('');
      $("#rss_download_setting").val('');
      $("#over_edition").prop("checked", false);
      $("#tc_cam").prop("checked", false);
      sync_rss_edition_mutex();
      select_SelectALL(false, "rss_sites");
      select_SelectALL(false, "search_sites");
    }
  };

  // 订阅按钮点击流程已随接口带回默认设置，直接回填；其他入口打开弹窗时再单独请求
  if (default_setting !== undefined) {
    apply_default_setting(default_setting || null);
  } else {
    axios_post_do("get_default_rss_setting", { mtype: mtype }, function (ret) {
      apply_default_setting((ret.code === 0 && ret.data) ? ret.data : null);
    });
  }

  $("#rss_delete_btn").hide();
  $("[name='rss_edit_btn']").hide();
  $("[name='rss_add_btn']").show();
  $("#modal-manual-rss").modal('show');

}

// 显示编辑订阅
function show_edit_rss_media_modal(rssid, type) {

  $("#system-media-modal").modal('hide');
  $("#rss_id").val(rssid);
  $("#rss_type").val(type);
  const is_tv = type === "TV" || type === "电视剧";
  $("#rss_modal_title").text("编辑订阅-" + (is_tv ? "电视剧" : "电影"));
  $("#rss_tc_cam_div").toggle(!is_tv);

  // 刷新下拉框，站点列表渲染完成后才能回显选中的站点
  const sites_ready = refresh_rss_download_setting_dirs();

  // 获取订阅信息
  axios_post_do("rss_detail", { "rssid": rssid, "rsstype": type }, function (ret) {
    if (ret.code === 0) {
      $("#rss_tmdbid").val(ret.detail.tmdbid);
      $("#rss_name").val(ret.detail.name).attr("readonly", true);
      $("#rss_year").val(ret.detail.year).attr("readonly", true);
      $("#rss_keyword").val(ret.detail.keyword);
      if (type == "MOV" || type == "电影") {
        $("#rss_tv_season_div").hide();
        $("#rss_season").val("");
        $("#rss_total_ep").val("");
        $("#rss_current_ep").val("");
      } else {
        $("#rss_tv_season_div").show();
        if (ret.detail.season) {
          $("#rss_season").val(parseInt(ret.detail.season.replace("S", "")));
        } else {
          $("#rss_season").val("");
        }
        if (ret.detail.total_ep) {
          $("#rss_total_ep").val(ret.detail.total_ep);
        } else {
          $("#rss_total_ep").val("");
        }
        if (ret.detail.current_ep) {
          $("#rss_current_ep").val(ret.detail.current_ep);
        } else {
          $("#rss_current_ep").val("");
        }
      }
      if (ret.detail.over_edition) {
        $("#over_edition").prop("checked", true);
      } else {
        $("#over_edition").prop("checked", false);
      }
      $("#tc_cam").prop("checked", !!ret.detail.tc_cam);
      sync_rss_edition_mutex();
      $("#rss_restype").val(ret.detail.filter_restype);
      $("#rss_pix").val(ret.detail.filter_pix);
      $("#rss_team").val(ret.detail.filter_team);
      $("#rss_rule").val(ret.detail.filter_rule);
      $("#rss_include").val(ret.detail.filter_include);
      $("#rss_exclude").val(ret.detail.filter_exclude);
      $("#rss_download_setting").val(ret.detail.download_setting);
      refresh_savepath_select('rss_save_path', false, ret.detail.download_setting);
      check_manual_input_path("rss_save_path", "rss_save_path_manual", ret.detail.save_path);
      // 空列表表示不启用该渠道，按实际选中的站点回显
      sites_ready.then(function () {
        select_SelectPart(ret.detail.rss_sites || [], 'rss_sites');
        select_SelectPart(ret.detail.search_sites || [], 'search_sites');
      });
      $("[name='rss_add_btn']").hide();
      $("[name='rss_edit_btn']").show();
      $("#rss_delete_btn").attr("href",
        `javascript:remove_rss_manual('${ret.detail.type}','${ret.detail.name}','${ret.detail.year}','${rssid}')`)
        .show();
      $("#modal-manual-rss").modal('show');
    }
  });
}

// 显示订阅成功（带后续操作）
function show_rss_success_modal(rssid, type, text) {
  $("#system_success_action_message").text(text);
  $("#system_success_action_div").hide();
  $("#system-success-action-modal").modal('show');
}

// 刷新规则下拉框
function refresh_filter_select(obj_id, aync = true) {
  axios_post_do("get_filterrules", {}, function (ret) {
    if (ret.code === 0) {
      let rule_select = $(`#${obj_id}`);
      let rule_select_content = `<option value="">站点规则</option>`;
      for (let ruleGroup of ret.ruleGroups) {
        rule_select_content += `<option value="${ruleGroup.id}">${ruleGroup.name}</option>`;
      }
      rule_select.empty().append(rule_select_content);
    }
  });
}

// 刷新RSS站点下拉框
function refresh_rsssites_select(obj_id, item_name, aync = true) {
  return axios_post_do("get_sites", { rss: true, basic: true }, function (ret) {
    if (ret.code === 0) {
      let rsssites_select = $(`#${obj_id}`);
      let rsssites_select_content = "";
      if (ret.sites.length > 0) {
        rsssites_select.parent().parent().show();
      } else {
        rsssites_select.parent().parent().hide();
      }
      for (let site of ret.sites) {
        rsssites_select_content += `
        <label class="form-selectgroup-item">
          <input type="checkbox" name="${item_name}" value="${site.name}" class="form-selectgroup-input">
          <span class="form-selectgroup-label">${site.name}</span>
        </label>`;
      }
      rsssites_select.empty().append(rsssites_select_content);
    }
  });
}

// 刷新搜索站点列表
function refresh_searchsites_select(obj_id, item_name, aync = true) {
  return axios_post_do("get_indexers", { check: true, basic: true }, function (ret) {
    if (ret.code === 0) {
      let searchsites_select = $(`#${obj_id}`);
      let searchsites_select_content = "";
      if (ret.indexers.length > 0) {
        searchsites_select.parent().parent().show();
      } else {
        searchsites_select.parent().parent().hide();
      }
      for (let indexer of ret.indexers) {
        searchsites_select_content += `
        <label class="form-selectgroup-item">
          <input type="checkbox" name="${item_name}" value="${indexer.name}" class="form-selectgroup-input">
          <span class="form-selectgroup-label">${indexer.name}</span>
        </label>`;
      }
      searchsites_select.empty().append(searchsites_select_content);
    }
  });
}

// 刷新搜索站点下拉框
function refresh_site_options(obj_id, show_all = false) {
  axios_post_do("get_indexers", { check: true, basic: true }, function (ret) {
    if (ret.code === 0) {
      let site_options = '';
      if (show_all) {
        site_options += `<option value="">全部</option>`;
      }
      for (let indexer of ret.indexers) {
        site_options += `<option value="${indexer.name}">${indexer.name}</option>`;
      }
      $(`#${obj_id}`).empty().append(site_options);
    }
  });
}

// 刷新保存路径
function refresh_savepath_select(obj_id, aync = true, sid = "", is_default = false, site = "") {
  let savepath_select = $(`#${obj_id}`);
  let savepath_input_manual = $(`#${obj_id}_manual`);
  let savepath_select_content = `<option value="" selected>自动</option>`;
  if (!sid && !is_default && !site) {
    savepath_select_content += `<option value="manual">--手动输入--</option>`;
    savepath_select.empty().append(savepath_select_content);
    savepath_input_manual.hide();
    savepath_select.show();
  } else {
    axios_post_do("get_download_dirs", { sid: sid, site: site }, function (ret) {
      if (ret.code === 0) {
        for (let path of ret.paths) {
          savepath_select_content += `<option value="${path}">${path}</option>`;
        }
        savepath_select_content += `<option value="manual">--手动输入--</option>`;
        savepath_select.empty().append(savepath_select_content);
        savepath_input_manual.hide();
        savepath_select.show();
      }
    });
  }

}

// 切换手动输入
function check_manual_input_path(select_id, input_id, manual_path = null) {
  let savepath_select = $(`#${select_id}`);
  let savepath_input_manual = $(`#${input_id}`);
  if (manual_path !== null) {
    savepath_select.val(manual_path)
    if (manual_path !== "" && savepath_select.val() === null) {
      savepath_input_manual.val(manual_path);
      savepath_select.val("manual");
      savepath_select.hide();
      savepath_input_manual.show();
    } else {
      savepath_input_manual.val("");
    }
  } else if (savepath_select.val() === "manual") {
    savepath_select.hide();
    savepath_input_manual.show();
  }
}

// 获取保存路径
function get_savepath(select_id, input_id) {
  let savepath = $(`#${select_id}`).val();
  if (savepath === "manual" || savepath === null) {
    return $(`#${input_id}`).val();
  } else {
    return savepath;
  }
}

// 刷新下载设置
function refresh_downloadsetting_select(obj_id, aync = true, is_default = false) {
  let default_content = (!is_default) ? "站点设置" : "默认";
  axios_post_do("get_download_setting", {}, function (ret) {
    if (ret.code === 0) {
      let downloadsetting_select = $(`#${obj_id}`);
      let downloadsetting_select_content = `<option value="" selected>${default_content}</option>`;
      for (let downloadsetting of ret.data) {
        downloadsetting_select_content += `<option value="${downloadsetting.id}">${downloadsetting.name}</option>`;
      }
      downloadsetting_select.empty().append(downloadsetting_select_content);
    }
  });
}

// 刷新订阅框的下载设置及目录等选项
function refresh_rss_download_setting_dirs() {
  // 返回站点列表渲染完成的 Promise，供弹窗回显已选站点
  const sites_ready = Promise.all([
    refresh_rsssites_select("rss_sites_group", "rss_sites", false),
    refresh_searchsites_select("rss_search_sites_group", "search_sites", false)
  ]).catch(function () {
    // 站点列表加载失败时不影响弹窗使用
  });
  refresh_filter_select("rss_rule", false);
  refresh_downloadsetting_select("rss_download_setting", false);
  refresh_savepath_select("rss_save_path", false, $("#rss_download_setting").val());
  return sites_ready;
}

// 刷新下载框的下载设置及目录选项
function refresh_search_download_setting_dirs(is_default, site = "") {
  refresh_downloadsetting_select("search_download_setting", false, is_default);
  refresh_savepath_select("search_download_dir", true, $("#search_download_setting").val(), is_default, site);
}

// 显示下载提示框
function show_download_modal(id, name, site = undefined, func = undefined, show_type = undefined) {
  $("#search_download_id").val(id);
  $("#search_download_name").val(name);
  $("#search_download_message").text(`新增下载 ${name}`);
  // 根据下载设置刷新下载目录选项
  // 正在下载页面新增下载添加默认而非站点设置
  if (show_type) {
    refresh_search_download_setting_dirs(true);
    $("#search_download_setting").attr("onchange", "refresh_savepath_select('search_download_dir', true, $(this).val(), true)")
  } else if (site) {
    refresh_search_download_setting_dirs(false, site);
    $("#search_download_setting").attr("onchange", `refresh_savepath_select('search_download_dir', true, $(this).val(), false, "${site}")`)
  } else {
    refresh_search_download_setting_dirs(false);
    $("#search_download_setting").attr("onchange", "refresh_savepath_select('search_download_dir', true, $(this).val(), false)")
  }

  $("#torrent_urls").val("");
  if (show_type === 'torrent') {
    $("#torrent_files").show();
    $("#torrent_urls").hide();
  } else if (show_type === 'url') {
    $("#torrent_urls").show();
    $("#torrent_files").hide();
  } else {
    $("#torrent_files").hide();
    $("#torrent_urls").hide();
  }

  // 绑定下载按钮事件
  if (func) {
    $("#search_download_btn").unbind("click").click(func);
  } else {
    $("#search_download_btn").unbind("click").click(download_link);
  }
  // 清空
  if (TorrentDropZone) {
    TorrentDropZone.removeAllFiles();
  }

  $("#modal-search-download").modal('show');
}

// 点击链接下载
function download_link() {
  const id = $("#search_download_id").val();
  const name = $("#search_download_name").val();
  const dir = get_savepath("search_download_dir", "search_download_dir_manual");
  const setting = $("#search_download_setting").val();
  $("#modal-search-download").modal('hide');
  axios_post_do("download", { "id": id, "dir": dir, "setting": setting }, function (ret) {
    if (ret.retcode === 0) {
      show_success_modal(`${name} 添加下载成功！`);
    } else {
      show_fail_modal(`${name} 添加下载失败 ${ret.retmsg}！`);
    }
  });
}

// 显示搜索弹框
function show_quick_search_modal() {
  $('#quick-search-keywords').val('');
  $("#quick-search-modal").modal("show");
  // 快速搜索选项刷新
  refresh_site_options("advanced_search_site", true);
  refresh_filter_select("advanced_search_rule");
}

// 搜索
function quickSearchMedia() {

  var search_keyword = $('#quick-search-keywords').val();
  var types = [...$('input[name="search-type"]:checked')].map(el => el.value).join(',');
  var search_type = 'ALL';
  if (types == 'MOV') {
    search_type = 'MOV';
  } else if (types == 'TV') {
    search_type = 'TV';
  } 

  var search_source = $('#icon-source-trigger').attr('data-id');
  if (search_source === "person") {
    navmenu("discovery_person", {
      title: "演员搜索",
      subtitle: search_keyword,
      keyword: search_keyword
    });
  } else {
    navmenu("recommend", {
      type: "SEARCH",
      title: "搜索结果",
      subtitle: search_keyword,
      keyword: search_keyword,
      source: search_source,
      subtype: search_type
    });
  }

}

// 开始高级搜索
function search_media_advanced() {
  let keyword;
  // 读取数据
  const search_name = $("#advanced_search_name").val();
  if (!search_name) {
    $("#advanced_search_name").addClass("is-invalid");
    return;
  } else {
    $("#advanced_search_name").removeClass("is-invalid");
  }
  const search_type = $("#advanced_search_type").val();
  const search_season = $("#advanced_search_season").val();
  const search_year = $("#advanced_search_year").val();
  const search_site = $("#advanced_search_site").val();
  const search_restype = $("#advanced_search_restype").val();
  const search_pix = $("#advanced_search_pix").val();
  const sp_state = $("#advanced_sp_state").val();
  const search_rule = $("#advanced_search_rule").val();
  // 拼装请求
  if (search_type) {
    keyword = search_type + " " + search_name;
  } else {
    keyword = search_name;
  }
  if (search_year) {
    keyword = keyword + " " + search_year;
  }
  if (search_season) {
    keyword = keyword + " " + search_season;
  }
  const filters = {
    "site": search_site,
    "restype": search_restype,
    "pix": search_pix,
    "sp_state": sp_state,
    "rule": search_rule
  };
  const param = { "search_word": keyword, "filters": filters, "unident": true };
  $("#quick-search-modal").modal("hide");

  // 显示进度条
  show_progress_modal(`正在搜索 ${keyword} ...`, "search");

  // 发起请求
  axios_post("/search", param, function (ret) {

    // 请求失败
    if (ret.code != 0) {
      hide_progress_modal();
      show_fail_modal(ret.msg, function () {$("#quick-search-modal").modal("show");});
      return;
    }

    // 刷新进度
    show_progress_info(ret.task_id, function(resultData) {
    
      // 没有搜索到内容, 不跳转
      if (resultData && resultData.result == 0) {
        show_fail_modal('未搜索到任何资源', function () { $("#quick-search-modal").modal("show"); });
        return;
      }

      // 切换到结果页
      navmenu('search', { s: keyword });

    });

  }, false);
}

// 打开路径选择框
function openFileBrowser(el, root, filter, on_folders, on_files, close_on_select) {
  if (on_folders === undefined) on_folders = true;
  if (on_files === undefined) on_files = true;
  if (!filter && !on_files) filter = 'HIDE_FILES_FILTER';
  if (!root.trim()) root = "";
  let p = $(el);
  // Skip is fileTree is already open
  if (p.next().hasClass('fileTree')) return null;
  // create a random id
  const r = Math.floor((Math.random() * 1000) + 1);
  // Add a new span and load fileTree
  p.after("<div id='fileTree" + r + "' class='fileTree card shadow-sm' style='z-index: 99999;'></div>");
  const ft = $('#fileTree' + r);
  // 关闭时同时解绑全局监听，避免每打开一次就残留一个 document 处理器
  const closeNs = 'mouseup.fileTree' + r;
  const closeTree = function () {
    $(document).off(closeNs);
    p.off('keydown.fileTree');
    ft.slideUp('fast', function () {
      ft.remove();
    });
  };
  ft.fileTree({
    script: 'dirlist',
    root: root,
    filter: filter,
    allowBrowsing: true
  },
    function (file) {
      if (on_files) {
        p.val(file);
        p.trigger('change');
        if (close_on_select) {
          closeTree();
        }
      }
    },
    function (folder) {
      if (on_folders) {
        p.val(folder);
        p.trigger('change');
        if (close_on_select) {
          closeTree();
        }
      }
    });
  // Format fileTree according to parent position, height and width
  ft.css({ 'left': p.position().left, 'top': (p.position().top + p.outerHeight()), 'width': (p.parent().width()) });
  // close if click elsewhere
  $(document).on(closeNs, function (e) {
    if (!ft.is(e.target) && ft.has(e.target).length === 0) {
      closeTree();
    }
  });
  // close if parent changed
  p.off('keydown.fileTree').on('keydown.fileTree', function () {
    closeTree();
  });
  // Open fileTree
  ft.slideDown('fast');
}

// 名称识别测试
function media_name_test(name, result_div, func, subtitle) {
  if (!name) {
    return;
  }
  axios_post_do("name_test", { "name": name, "subtitle": subtitle || "" }, function (ret) {
    if (func) {
      func();
    }
    if (ret.code === 0) {
      media_name_test_ui(ret.data, result_div);
    }
  });
}

// 处理识别结果UI
function media_name_test_ui(data, result_div) {
  // 希望chips按此数组的顺序生成..
  $(`#${result_div}`).empty();
  const sort_array = ["rev_string", "ignored_words", "replaced_words", "offset_words",
    "type", "category", "name", "title", "tmdbid", "year", "season_episode", "part",
    "restype", "effect", "pix", "resource_frame", "video_codec", "audio_codec", "team", "customization"]
  // 调用组件实例的自定义方法.. 一次性添加chips
  document.querySelector(`#${result_div}`).add_chips_all(sort_array, data);
}

// 显示手动识别转移框
// manual_type: 1-未识别手动识别，2-历史记录手动识别，3-自定义识别
// media_type: 电影，电视剧，动漫
function show_manual_transfer_modal(manual_type, inpath, syncmod, media_type, unknown_id, transferlog_id) {
  // 初始化类型
  if (!syncmod) {
    syncmod = $("#page-content").data('defaultSyncMode');
  }
  let source = CurrentPageUri;
  $("#rename_source").val(source);
  $("#rename_manual_type").val(manual_type);
  if (manual_type === 3) {
    $('#rename_header').text("自定义识别");
    $('#rename_path_div').hide();
    $('#rename_inpath_div').show();
    $('#rename_outpath_div').show();
    if (inpath) {
      $("#rename_inpath").val(inpath);
    } else {
      $("#rename_inpath").val($("#page-content").data('defaultPath'));
    }
    $("#rename_outpath").val('');
    $("#rename_syncmod_customize").val(syncmod);
    $("#unknown_id").val("");
    $("#transferlog_id").val("");
  } else {
    $('#rename_header').text("手动识别");
    $('#rename_path_div').show();
    $('#rename_inpath_div').hide();
    $('#rename_outpath_div').hide();
    $("#rename_path").val(inpath);
    $("#rename_syncmod_manual").val(syncmod);
    $("#unknown_id").val(unknown_id);
    $("#transferlog_id").val(transferlog_id);
  }

  // 初始化媒体类型
  if (media_type === "电视剧") {
    $("#rename_type_tv").prop("checked", true);
    $("#rename_type_mov").removeProp("checked");
    $("#rename_type_anime").removeProp("checked");
    $("#rename_season_div").show();
    $("#rename_specify_episode_div").show();
    $("#rename_episode_div").show();
  } else if (media_type === "动漫") {
    $("#rename_type_anime").prop("checked", true);
    $("#rename_type_tv").removeProp("checked");
    $("#rename_type_mov").removeProp("checked");
    $("#rename_season_div").show();
    $("#rename_specify_episode_div").show();
    $("#rename_episode_div").show();
  } else {
    $("#rename_type_mov").prop("checked", true);
    $("#rename_type_tv").removeProp("checked");
    $("#rename_type_anime").removeProp("checked");
    $("#rename_season_div").hide();
    $("#rename_specify_episode_div").hide();
    $("#rename_episode_div").hide();
    $("#rename_season").val("");
  }

  // 清空输入框
  $("#rename_min_filesize").val("");
  $("#rename_specify_episode").val("");
  $("#rename_specify_part").val("");
  $("#rename_episode").val("");
  $("#rename_episode_details").val("");
  $("#rename_episode_offset").val("");
  $("#rename_season").val("");
  $("#rename_tmdb").val("");

  // 显示窗口
  $("#modal-media-identification").modal("show");

}

// 重新识别
function re_identification(flag, ids) {
  axios_post_do("re_identification", { "flag": flag, "ids": ids }, function (ret) {
    if (ret.retcode == 0) {
      navmenu(flag);
    } else {
      show_fail_modal(`重新识别失败：${ret.retmsg}！`);
    }
  });
}

// 选择手动转移类型
function switch_rename_type(obj) {
  if (obj.value === 'MOV') {
    $("#rename_season_div").hide();
    $("#rename_specify_episode_div").hide();
    $("#rename_episode_div").hide();
    $("#rename_season").val('');
  } else {
    $("#rename_season_div").show();
    $("#rename_specify_episode_div").show();
    $("#rename_episode_div").show();
  }
}

// 执行手动识别转移
function manual_media_transfer() {
  let syncmod;
  const source = $("#rename_source").val();
  const manual_type = $("#rename_manual_type").val();
  const type = $('input:radio[name=rename_type]:checked').val();
  const path = $("#rename_path").val();
  const inpath = $("#rename_inpath").val();
  const outpath = $("#rename_outpath").val();
  if (manual_type == '3') {
    syncmod = $("#rename_syncmod_customize").val();
  } else {
    syncmod = $("#rename_syncmod_manual").val();
  }
  const tmdb = $("#rename_tmdb").val();
  const season = $("#rename_season").val();
  const specify_episode = $("#rename_specify_episode").val();
  const specify_episode_part = $("#rename_specify_part").val();
  const episode_format = $("#rename_episode").val();
  const episode_details = $("#rename_episode_details").val();
  const episode_offset = $("#rename_episode_offset").val();
  const min_filesize = $("#rename_min_filesize").val();
  const logid = $("#transferlog_id").val();
  const unknown_id = $('#unknown_id').val();

  if (manual_type == '1' && !unknown_id) {
    return;
  }

  if (manual_type == '2' && !logid) {
    return;
  }

  if (manual_type == '3') {
    if (!inpath) {
      $("#rename_inpath").addClass("is-invalid");
      return;
    } else {
      $("#rename_inpath").removeClass("is-invalid");
    }
  } else {
    if (!path) {
      $("#rename_path").addClass("is-invalid");
      return;
    } else {
      $("#rename_path").removeClass("is-invalid");
    }
  }

  if (min_filesize && isNaN(min_filesize)) {
    $("#rename_min_filesize").addClass("is-invalid");
    return;
  } else {
    $("#rename_min_filesize").removeClass("is-invalid");
  }

  if (specify_episode && !/^\d{1,5}(-\d{1,5})?$/.test(specify_episode)) {
    $("#rename_specify_episode").addClass("is-invalid");
    return;
  } else {
    $("#rename_specify_episode").removeClass("is-invalid");
  }

  if (specify_episode_part && !/^PART[0-9ABI]{0,2}$|^CD[0-9]{0,2}$|^DVD[0-9]{0,2}$|^DISK[0-9]{0,2}$|^DISC[0-9]{0,2}$/i.test(specify_episode_part)) {
    $("#rename_specify_part").addClass("is-invalid");
    return;
  } else {
    $("#rename_specify_part").removeClass("is-invalid");
  }

  if (episode_details && !/^\d{1,5},\d{1,5}$/.test(episode_details)) {
    $("#rename_episode_details").addClass("is-invalid");
    return;
  } else {
    $("#rename_episode_details").removeClass("is-invalid");
  }

  if (episode_offset && !/^-?\d{1,5}$/.test(episode_offset)) {
    $("#rename_episode_offset").addClass("is-invalid");
    return;
  } else {
    $("#rename_episode_offset").removeClass("is-invalid");
  }

  // 开始处理
  const data = {
    "inpath": inpath,
    "outpath": outpath,
    "syncmod": syncmod,
    "type": type,
    "tmdb": tmdb,
    "season": season,
    "episode_format": episode_format,
    "episode_details": spaceTrim(specify_episode) === '' ? episode_details : specify_episode,
    "episode_part": specify_episode_part,
    "episode_offset": episode_offset,
    "min_filesize": min_filesize,
    "unknown_id": unknown_id,
    "path": path,
    "logid": logid
  };
  $('#modal-media-identification').modal('hide');
  show_progress_modal("手动转移 " + inpath);

  let cmd = (manual_type === '3') ? "rename_udf" : "rename"

  axios_post_do(cmd, data, function (ret) {

    // 请求失败
    if (ret.code !== 0) {
      hide_progress_modal();
      show_fail_modal(ret.msg || '转移失败', function () { $('#modal-media-identification').modal('show'); });
      return;
    }

    // 后台转移，通过SSE刷新进度
    show_progress_info(ret.task_id, function (resultData) {

      const result = resultData ? resultData.result : null;

      if (result && result.code === 0) {
        show_success_modal(inpath + "处理成功！", function () {
          // 转移
          if (manual_type === '3' && typeof window.refresh_files === "function") {
            window.refresh_files();
            return;
          }
          navmenu(source);
        });
      } else {
        // 处理失败
        show_fail_modal((result && result.msg) || '转移失败', function () { $('#modal-media-identification').modal('show'); });
      }

    });

  }, false);
}

// 查示查询TMDBID的对话框
function show_search_tmdbid_modal(val_obj, modal_id) {
  $("#" + modal_id).modal("hide");
  $("#search_tmdbid_btn").unbind("click").click(function () {
    let tmdbid = $("#search_tmdbid_list input:radio[name=search_tmdbid_check]:checked").val();
    $("#" + val_obj).val(tmdbid);
    $("#search-tmdbid-modal").modal("hide");
    $("#" + modal_id).modal("show");
  });
  $("#search-tmdbid-modal").modal("show");
}

//根据名称查询TMDBID
function search_tmdbid_by_name(keyid, resultid) {
  let name = $("#" + keyid).val();
  if (!name) {
    $("#" + keyid).addClass("is-invalid");
    return;
  } else {
    $("#" + keyid).removeClass("is-invalid");
  }
  $("#" + keyid).prop("disabled", true);
  axios_post_do("search_media_infos", { "keyword": name, "searchtype": "tmdb" }, function (ret) {
    $("#" + keyid).prop("disabled", false);
    if (ret.code == 0) {
      let data = ret.result;
      let html = '';
      if (data.length > 0) {
        for (let i = 0; i < data.length; i++) {
          html += `<div class="list-group-item" onclick="$(this).find('input:radio').prop('checked', true);"><div class="row align-items-center">`;
          html += `<div class="col-auto"><input type="radio" name="search_tmdbid_check" value="${data[i].tmdb_id}" class="form-check-input"></div>`;
          html += `<div class="col-auto"><img class="rounded w-5 shadow-sm" src="${data[i].image}" onerror="this.src='../static/img/no-image.svg'"></div>`;
          html += `<div class="col text-truncate"><a href="${data[i].link}" target="_blank" class="text-reset d-block">${data[i].title} (${data[i].year})</a><div class="text-muted mt-n1 text-wrap" style="-webkit-line-clamp:3; display: -webkit-box; -webkit-box-orient:vertical; overflow:hidden; text-overflow: ellipsis;">${data[i].overview}</div></div>`;
          html += `</div></div>`;
        }
        $("#" + resultid).html(html);
      } else {
        $("#" + resultid).html('<div class="list-group-item text-center text-muted">未找到相关信息</div>');
      }
    } else {
      $("#" + resultid).html(`<div class="list-group-item text-center text-muted">${ret.msg}</div>`);
    }
  });
}

//WEB页面发送消息
function send_web_message(obj) {
  if (!obj) {
    return
  }
  let text;
  // 如果是jQuery对像
  if (obj instanceof jQuery) {
    text = obj.val();
    obj.val("");
  } else {
    text = obj;
  }
  // 消息交互
  if (!MessageWS) {
    return;
  }
  MessageWS.send(JSON.stringify({ "text": text }));
  // 显示自己发送的消息
  $("#system-messages").prepend(`<div class="list-group-item">
      <div class="row align-items-center">
        <div class="col text-truncate text-end">
          <span class="text-wrap">${text}</span>
          <div class="d-block text-muted text-truncate mt-n1 text-wrap text-end">${new Date().format("yyyy-MM-dd hh:mm:ss")}</div>
        </div>
        <div class="col-auto">
          <span class="avatar">
            <svg xmlns="http://www.w3.org/2000/svg" class="icon icon-tabler icon-tabler-user" width="24" height="24" viewBox="0 0 24 24" stroke-width="2" stroke="currentColor" fill="none" stroke-linecap="round" stroke-linejoin="round">
               <path stroke="none" d="M0 0h24v24H0z" fill="none"></path>
               <path d="M8 7a4 4 0 1 0 8 0a4 4 0 0 0 -8 0"></path>
               <path d="M6 21v-2a4 4 0 0 1 4 -4h4a4 4 0 0 1 4 4v2"></path>
            </svg>
          </span>
        </div>
      </div>
    </div>`);
  // 滚动到顶部
  $(".offcanvas-body").animate({ scrollTop: 0 }, 300);
}

// 生成空的表单元素
function gen_form_empty_elements(obj_fileds) {

  let $container = $("<div>");

  let row;
  let index = 0;

  $.each(obj_fileds, function (fieldId, fieldAttr) {
    if (index % 2 === 0) {
      row = $('<div class="row"></div>');
      $container.append(row);
    }

    let colClass = (fieldAttr.type === "switch") ? "col-12" : "col-lg-6";
    let $col = $('<div>').addClass(colClass);
    let $mb = $('<div class="mb-3"></div>');

    if (fieldAttr.type === "switch") {
      let $label = $('<label class="form-check form-switch"></label>');
      let $input = $('<input type="checkbox" class="form-check-input">')
        .attr("id", fieldAttr.id);

      if (fieldAttr.default) {
        $input.prop("checked", true);
      }

      let $span = $('<span class="form-check-label"></span>').text(fieldAttr.title);

      if (fieldAttr.tooltip) {
        let $help = $('<span class="form-help">?</span>')
          .attr("title", fieldAttr.tooltip)
          .attr("data-bs-toggle", "tooltip")
          .attr("data-bs-html", "true");
        $span.append($help);
      }

      $label.append($input).append($span);
      $mb.append($label);
    } else {
      let $label = $('<label class="form-label"></label>')
        .text(fieldAttr.title);
      if (fieldAttr.required) $label.addClass("required");

      if (fieldAttr.tooltip) {
        let $help = $('<span class="form-help">?</span>')
          .attr("title", fieldAttr.tooltip)
          .attr("data-bs-toggle", "tooltip")
          .attr("data-bs-html", "true");
        $label.append($help);
      }

      $mb.append($label);

      if (fieldAttr.type === "select") {
        let $select = $('<select class="form-select"></select>')
          .attr("id", fieldAttr.id);

        $.each(fieldAttr.options, function (OptionValue, OptionTitle) {
          let $opt = $('<option></option>')
            .attr("value", OptionValue)
            .text(OptionTitle);
          if (fieldAttr.default === OptionValue) {
            $opt.prop("selected", true);
          }
          $select.append($opt);
        });

        $mb.append($select);
      } else {
        let $input = $('<input class="form-control">')
          .attr("type", fieldAttr.type)
          .attr("id", fieldAttr.id)
          .attr("placeholder", fieldAttr.placeholder || "")
          .val(fieldAttr.default || "");
        $mb.append($input);
      }
    }

    $col.append($mb);
    row.append($col);

    index++;
  });

  return $container.html();

}

// 主题切换
function theme_toggle(element) {

  const theme = $(element).data("id");
  const newTheme = theme ?? "light";

  applyTheme(newTheme);

}

// 主题设置
function applyTheme(targetTheme) {

  const theme = ["light", "dark", "midnight"].includes(targetTheme) ? targetTheme : "light";
  // 午夜紫基于暗色主题，需同时挂上 theme-dark，复用既有的暗色样式规则
  const bsTheme = theme === "midnight" ? "dark" : theme;

  document.body.classList.remove("theme-dark", "theme-light", "theme-midnight");
  document.body.classList.add("theme-" + theme);
  if (theme === "midnight") {
    document.body.classList.add("theme-dark");
  }

  document.documentElement.classList.remove("theme-dark", "theme-light", "theme-midnight");
  document.documentElement.classList.add("theme-" + theme);

  // 保存到 localStorage
  localStorage.setItem("theme", theme);
  // 绑定
  document.documentElement.setAttribute('data-bs-theme', bsTheme);

  $("html").attr("data-bs-theme", bsTheme);

}

function do_copy_indexer() {

  // 清空绑定数据
  $("#modal-manual-indexer").data("indexer", NaN);

  $("#indexer-id").val("").prop("disabled", false);
  $("#indexer-name").val("").prop("disabled", false);
  $("#indexer-url").val("");

  // 标题调整
  $("#indexer-modal-title").text("复制索引站点");
  // 按钮显隐
  $("[name='indexer-add-btn']").show();
  $("[name='indexer-edit-btn']").hide();
  $("[name='indexer-copy-btn']").hide();

}

function do_add_indexer() {

  var indexer_id = $("#indexer-id").val().trim();
  if (!indexer_id || indexer_id == '' ) {
    show_fail_modal('站点ID不能为空');
    return
  }

  if (indexer_id == BASE_INDEXER_ID || indexer_id.startsWith(BASE_INDEXER_ID + '@')) {
    show_fail_modal('基础索引配置ID不可使用');
    return
  }

  var indexer_name = $("#indexer-name").val().trim();
  if (!indexer_name || indexer_name == '' ) {
    show_fail_modal('站点名称不能为空');
    return
  }

  var indexer_url = $("#indexer-url").val().trim();
  if (!indexer_url || !isUrl(indexer_url)) {
    show_fail_modal('站点地址无效, 请重新编辑');
    return
  }

  var search_cfg = $('#search_cfg').val();
  if (!object_json_valid(search_cfg, false)) {
    show_fail_modal('搜索配置不合法，请检查后重试');
    return
  }

  var torrent_cfg = $('#torrent_cfg').val();
  if (!object_json_valid(torrent_cfg, false)) {
    show_fail_modal('种子过滤配置不合法，请检查后重试');
    return
  }

  var category_cfg = $('#category_cfg').val();
  if (!object_json_valid(category_cfg, true)) {
    show_fail_modal('目录配置不合法，请检查后重试');
    return
  }

  var parser_type = $('#indexer-parser-type').val();

  const data = {
    "id": indexer_id,
    "name": indexer_name,
    "domain": indexer_url,
    "parser": parser_type,
    "search": zip_json(search_cfg),
    "torrents": zip_json(torrent_cfg),
    "category": zip_json(category_cfg)
  };

  axios_post_do("add_indexer", data, function (ret) {
    if (ret.code === 0) {
      $("#modal-manual-indexer").modal("hide");
      show_success_modal("新增索引站点成功!");
    } else {
      $("#modal-manual-indexer").modal("hide");
      show_fail_modal(`新增索引站点失败：${ret.msg}!`, function () {
        $("#modal-manual-indexer").modal("show");
      });
    }
  });

}

function do_update_indexer() {

  var current_indexer = $("#modal-manual-indexer").data("indexer");
  if (!current_indexer) {
    show_fail_modal('系统异常, 请重新编辑');
    return
  }

  var indexer_id = $("#indexer-id").val();
  if (current_indexer.id != indexer_id) {
    show_fail_modal('站点ID不一致, 请重新编辑');
    return
  }

  if (indexer_id == BASE_INDEXER_ID || indexer_id.startsWith(BASE_INDEXER_ID + '@')) {
    show_fail_modal('基础索引配置不允许修改');
    return
  }

  var indexer_url = $("#indexer-url").val();
  if (!indexer_url || !isUrl(indexer_url)) {
    show_fail_modal('站点地址无效, 请重新编辑');
    return
  }
  if (indexer_url == current_indexer.domain) {
    indexer_url = NaN
  }

  var search_cfg = $('#search_cfg').val();
  if (!object_json_valid(search_cfg, false)) {
    show_fail_modal('搜索配置不合法，请检查后重试');
    return
  }

  var torrent_cfg = $('#torrent_cfg').val();
  if (!object_json_valid(torrent_cfg, false)) {
    show_fail_modal('种子过滤配置不合法，请检查后重试');
    return
  }

  var category_cfg = $('#category_cfg').val();
  if (!object_json_valid(category_cfg, true)) {
    show_fail_modal('目录配置不合法，请检查后重试');
    return
  }

  var parser_type = $('#indexer-parser-type').val();

  var search_param = $('#indexer-search-params').val();
  var source_type = select_GetSelectedVAL('indexer-source-type').join(',');
  var proxy = $('#indexer-proxy').prop('checked');
  var downloader = $("#indexer-download-setting").val();
  var en_expand = $('#indexer-en-expand').prop('checked');

  const data = {
    "id": indexer_id,
    "domain": indexer_url,
    "parser": parser_type,
    "search": zip_json(search_cfg),
    "torrents": zip_json(torrent_cfg),
    "category": zip_json(category_cfg),

    "proxy": proxy,
    "search_param": search_param,
    "source_type": source_type,
    "en_expand": en_expand,
    "downloader": downloader,
  };

  axios_post_do("update_indexer", data, function (ret) {
    if (ret.code === 0) {
      $("#modal-manual-indexer").modal("hide");
      show_success_modal("更新索引站点成功!");
    } else {
      $("#modal-manual-indexer").modal("hide");
      show_fail_modal(`更新索引站点失败：${ret.msg}!`, function () {
        $("#modal-manual-indexer").modal("show");
      });
    }
  });

};

// 按需加载 Ace 编辑器（仅在打开相关编辑弹窗时加载）
// libs 目录 URL 带内容版本，版本号由后端注入到 index.html 的 meta 中
const LIBS_VERSION = (document.querySelector('meta[name="libs-version"]') || {}).content || '';
const LIBS_VERSION_PATH = LIBS_VERSION ? LIBS_VERSION + '/' : '';
const ACE_SCRIPT_URL = document.currentScript
  ? new URL(`../libs/${LIBS_VERSION_PATH}ace/ace.js`, document.currentScript.src).href
  : `../static/libs/${LIBS_VERSION_PATH}ace/ace.js`;

let aceLoading = null;

function load_ace(callback) {
  if (window.ace) {
    if (callback) callback(window.ace);
    return Promise.resolve(window.ace);
  }

  if (!aceLoading) {
    aceLoading = new Promise((resolve, reject) => {
      const script = document.createElement('script');
      script.src = ACE_SCRIPT_URL;

      script.onload = () => {
        if (!window.ace) {
          reject(new Error('Ace 加载后未找到全局对象'));
          return;
        }

        try {
          if (window.ace.config) {
            const basePath = new URL('.', script.src).pathname.replace(/\/$/, '');
            window.ace.config.set('basePath', basePath);
          }
          resolve(window.ace);
        } catch (error) {
          reject(error);
        }
      };

      script.onerror = () => reject(new Error('Ace 编辑器加载失败'));
      document.head.appendChild(script);
    });
  }

  return aceLoading.then(
    (ace) => {
      if (callback) {
        try {
          callback(ace);
        } catch (error) {
          console.error('[Ace] 初始化编辑器失败:', error);
        }
      }
      return ace;
    },
    (error) => {
      aceLoading = null; // 允许后续重试
      console.error('[Ace] 加载失败:', error);
      if (typeof show_fail_modal === 'function') {
        show_fail_modal('编辑器加载失败，请刷新页面重试');
      }
    }
  );
}