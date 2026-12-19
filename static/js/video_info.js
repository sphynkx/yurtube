// Left menu of the management pages: short info about the video ("Info" block).
(function () {
  'use strict';
  var box = document.getElementById('mc-vinfo');
  if (!box) return;
  var id = box.getAttribute('data-video-id');
  if (!id) return;

  function dur(s) {
    s = Math.max(0, Math.round(s || 0));
    var h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), x = s % 60;
    var p = function (n) { return (n < 10 ? '0' : '') + n; };
    return h ? h + ':' + p(m) + ':' + p(x) : m + ':' + p(x);
  }
  function size(b) {
    if (!b) return '';
    var u = ['B', 'KB', 'MB', 'GB', 'TB'], i = 0, n = b;
    while (n >= 1024 && i < u.length - 1) { n /= 1024; i++; }
    return (i > 1 ? n.toFixed(1) : Math.round(n)) + ' ' + u[i];
  }
  function when(iso) {
    if (!iso) return '';
    var d = new Date(iso);
    if (isNaN(d.getTime())) return '';
    var p = function (n) { return (n < 10 ? '0' : '') + n; };
    return d.getFullYear() + '-' + p(d.getMonth() + 1) + '-' + p(d.getDate()) + ' ' + p(d.getHours()) + ':' + p(d.getMinutes());
  }
  function row(label, value, title) {
    if (!value) return null;
    var div = document.createElement('div');
    div.className = 'mc-vinfo-row';
    var l = document.createElement('span');
    l.className = 'mc-vinfo-l';
    l.textContent = label;
    var v = document.createElement('span');
    v.className = 'mc-vinfo-v';
    v.textContent = value;
    if (title) v.title = title;
    div.appendChild(l);
    div.appendChild(v);
    return div;
  }

  fetch('/manage/video-info?v=' + encodeURIComponent(id), { credentials: 'same-origin' })
    .then(function (r) { return r.json(); })
    .then(function (j) {
      box.textContent = '';
      if (!j || !j.ok) return;
      var rows = [
        row('Title', j.title, j.title),
        row('File', j.filename, j.filename),
        row('Length', j.duration_sec ? dur(j.duration_sec) : ''),
        row('Picture', j.width && j.height ? j.width + '\u00d7' + j.height : ''),
        row('Size', size(j.size_bytes)),
        row('Uploaded', when(j.created_at)),
        row('State', j.processing_status)
      ];
      rows.forEach(function (r) { if (r) box.appendChild(r); });
    })
    .catch(function () { box.textContent = ''; });
})();
