/* embed_builder.js — Live embed preview + save/load embeds */

const GUILD_ID = document.getElementById('embed-builder')?.dataset.guild;

// ─── State ────────────────────────────────────────────────────────────────────
let fields = [];

// ─── DOM refs ─────────────────────────────────────────────────────────────────
const refs = {
  color:          () => document.getElementById('eb-color'),
  authorName:     () => document.getElementById('eb-author-name'),
  title:          () => document.getElementById('eb-title'),
  titleUrl:       () => document.getElementById('eb-title-url'),
  description:    () => document.getElementById('eb-description'),
  thumbnail:      () => document.getElementById('eb-thumbnail'),
  image:          () => document.getElementById('eb-image'),
  footerText:     () => document.getElementById('eb-footer'),
  footerIcon:     () => document.getElementById('eb-footer-icon'),
  embedName:      () => document.getElementById('eb-name'),

  // Preview
  prevBar:        () => document.getElementById('prev-bar'),
  prevAuthor:     () => document.getElementById('prev-author'),
  prevTitle:      () => document.getElementById('prev-title'),
  prevDesc:       () => document.getElementById('prev-desc'),
  prevFields:     () => document.getElementById('prev-fields'),
  prevThumbnail:  () => document.getElementById('prev-thumbnail'),
  prevImage:      () => document.getElementById('prev-image'),
  prevFooter:     () => document.getElementById('prev-footer'),
  prevFooterIcon: () => document.getElementById('prev-footer-icon'),
  prevFooterText: () => document.getElementById('prev-footer-text'),
};

// Only same-origin image URLs reach <img>; original URLs remain in saved embeds.
function setPreviewImage(element, rawUrl) {
  if (!element) return;
  const value = (rawUrl || '').trim();
  if (element.dataset.previewUrl === value) return;
  element.dataset.previewUrl = value;
  clearTimeout(element._previewTimer);
  element.removeAttribute('src');
  element.style.display = 'none';
  const error = document.getElementById(`${element.id}-error`);
  if (error) error.hidden = true;
  if (!value) return;
  element._previewTimer = setTimeout(() => {
    const src = `/api/guild/${encodeURIComponent(GUILD_ID)}/embed-image-preview?url=${encodeURIComponent(value)}`;
    element.onload = () => {
      if (element.dataset.previewUrl !== value) return;
      element.style.display = 'block';
      if (error) error.hidden = true;
    };
    element.onerror = () => {
      if (element.dataset.previewUrl !== value) return;
      element.style.display = 'none';
      if (error) error.hidden = false;
    };
    element.src = src;
  }, 700);
}

// ─── Update preview in real time ──────────────────────────────────────────────
function updatePreview() {
  const color       = refs.color()?.value       || '#5865f2';
  const authorName  = refs.authorName()?.value  || '';
  const title       = refs.title()?.value       || '';
  const titleUrl    = refs.titleUrl()?.value    || '';
  const description = refs.description()?.value || '';
  const thumbnail   = refs.thumbnail()?.value   || '';
  const image       = refs.image()?.value       || '';
  const footerText  = refs.footerText()?.value  || '';
  const footerIcon  = refs.footerIcon()?.value  || '';

  // Color bar
  const bar = refs.prevBar();
  if (bar) bar.style.borderLeftColor = color;

  // Author
  const author = refs.prevAuthor();
  if (author) {
    author.style.display = authorName ? 'flex' : 'none';
    const nameEl = author.querySelector('.embed-author-name');
    if (nameEl) nameEl.textContent = authorName;
  }

function isSafeWebUrl(url) {
  if (!url || typeof url !== 'string') return false;
  try {
    const p = new URL(url.trim());
    return p.protocol === 'http:' || p.protocol === 'https:';
  } catch {
    return false;
  }
}

  // Title & Description Mockup Logic
  const prevTitle = refs.prevTitle();
  const prevDesc = refs.prevDesc();
  const hasTitle = Boolean(title);
  const hasDesc = Boolean(description);
  const isCompletelyEmpty = !hasTitle && !hasDesc && !authorName && fields.length === 0;

  if (prevTitle) {
    prevTitle.innerHTML = '';
    if (hasTitle) {
      prevTitle.style.display = 'block';
      if (titleUrl && isSafeWebUrl(titleUrl)) {
        const a = document.createElement('a');
        a.href = titleUrl.trim();
        a.target = '_blank';
        a.rel = 'noopener noreferrer';
        a.style.color = '#00b0f4';
        a.style.textDecoration = 'none';
        a.textContent = title;
        prevTitle.appendChild(a);
      } else {
        prevTitle.textContent = title;
      }
    } else if (isCompletelyEmpty) {
      prevTitle.style.display = 'block';
      prevTitle.textContent = '';
    } else {
      prevTitle.style.display = 'none';
    }
  }

  // Description
  if (prevDesc) {
    if (hasDesc) {
      prevDesc.textContent = description;
      prevDesc.style.display = 'block';
    } else if (isCompletelyEmpty) {
      prevDesc.style.display = 'block';
      prevDesc.textContent = '';
    } else {
      prevDesc.style.display = 'none';
    }
  }

  setPreviewImage(refs.prevThumbnail(), thumbnail);
  setPreviewImage(refs.prevImage(), image);

  // Footer
  const prevFooter = refs.prevFooter();
  if (prevFooter) {
    prevFooter.style.display = footerText ? 'flex' : 'none';
    const iconEl = refs.prevFooterIcon();
    const textEl = refs.prevFooterText();
    if (iconEl) {
      setPreviewImage(iconEl, footerIcon);
    }
    if (textEl) textEl.textContent = footerText;
  }

  // Fields
  renderPreviewFields();
}

function renderPreviewFields() {
  const container = refs.prevFields();
  if (!container) return;
  container.innerHTML = '';
  if (fields.length === 0) {
    container.style.display = 'none';
    return;
  }
  // Field inline chiếm 1/3 hàng (tối đa 3 cột như Discord); field thường chiếm cả hàng.
  container.style.display = 'flex';
  container.style.flexWrap = 'wrap';
  fields.forEach(f => {
    if (!f.name && !f.value) return;
    const div = document.createElement('div');
    div.className = 'preview-field' + (f.inline ? ' preview-field-inline' : '');
    div.style.flex = f.inline ? '0 0 calc(33.333% - 4px)' : '0 0 100%';
    div.style.minWidth = '0';
    if (f.name) {
      const nameEl = document.createElement('div');
      nameEl.className = 'preview-field-name';
      nameEl.textContent = f.name;
      div.appendChild(nameEl);
    }
    if (f.value) {
      const valEl = document.createElement('div');
      valEl.className = 'preview-field-value';
      valEl.textContent = f.value;
      div.appendChild(valEl);
    }
    container.appendChild(div);
  });
}

// ─── Field management ─────────────────────────────────────────────────────────
function addField(name = '', value = '', inline = false) {
  const idx = fields.length;
  fields.push({ name, value, inline });

  const container = document.getElementById('fields-container');
  if (!container) return;

  const row = document.createElement('div');
  row.className = 'field-row';
  row.dataset.idx = idx;
  row.innerHTML = `
    <div class="field-row-header">
      <span class="field-row-title">Field ${idx + 1}</span>
      <button class="remove-field-btn" onclick="removeField(${idx})" title="Xóa field">
        <i class="bi bi-x-lg"></i>
      </button>
    </div>
    <input class="form-control" placeholder="Tên field" value="${escHtml(name)}"
           oninput="fields[${idx}].name = this.value; updatePreview()">
    <textarea class="form-control" placeholder="Giá trị field" rows="2"
              oninput="fields[${idx}].value = this.value; updatePreview()">${escHtml(value)}</textarea>
    <label style="display:flex;align-items:center;gap:6px;font-size:0.8rem;color:var(--text-muted);cursor:pointer;">
      <input type="checkbox" ${inline ? 'checked' : ''} onchange="fields[${idx}].inline = this.checked; updatePreview()">
      Inline (hiển thị ngang hàng)
    </label>
  `;
  container.appendChild(row);
  updatePreview();
}

function removeField(idx) {
  fields.splice(idx, 1);
  // Re-render all field rows
  const container = document.getElementById('fields-container');
  if (!container) return;
  container.innerHTML = '';
  const saved = [...fields];
  fields = [];
  saved.forEach(f => addField(f.name, f.value, f.inline));
}

function escHtml(str) {
  return String(str ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

// ─── Get current embed data ───────────────────────────────────────────────────
function getEmbedData() {
  return {
    color:       refs.color()?.value,
    author:      { name: refs.authorName()?.value || '' },
    title:       refs.title()?.value || '',
    url:         refs.titleUrl()?.value || '',
    description: refs.description()?.value || '',
    thumbnail:   refs.thumbnail()?.value || '',
    image:       refs.image()?.value || '',
    footer:      {
      text:     refs.footerText()?.value || '',
      icon_url: refs.footerIcon()?.value || '',
    },
    fields: fields.filter(f => f.name || f.value),
  };
}

// ─── Save embed ───────────────────────────────────────────────────────────────
async function saveEmbed() {
  const name = refs.embedName()?.value?.trim();
  if (!name) {
    showToast('⚠️ Vui lòng nhập tên cho embed!', 'error');
    refs.embedName()?.focus();
    return;
  }
  const data = getEmbedData();
  try {
    const res = await fetch(`/api/guild/${GUILD_ID}/embeds`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name, embed: data }),
    });
    if (!res.ok) throw new Error('Failed');
    showToast('✅ Đã lưu embed: ' + name, 'success');
    setTimeout(() => window.location.reload(), 1000);
  } catch {
    showToast('❌ Lỗi khi lưu embed', 'error');
  }
}

// ─── Delete saved embed ───────────────────────────────────────────────────────
async function deleteEmbed(embedId) {
  if (!confirm('Xóa embed này?')) return;
  try {
    const res = await fetch(`/api/guild/${GUILD_ID}/embeds/${embedId}`, { method: 'DELETE' });
    if (!res.ok) throw new Error();
    const item = document.querySelector(`[data-embed-id="${embedId}"]`);
    if (item) {
      item.style.transition = 'opacity 0.3s, transform 0.3s';
      item.style.opacity = '0'; item.style.transform = 'translateX(20px)';
      setTimeout(() => item.remove(), 300);
    }
    showToast('🗑️ Đã xóa embed', 'success');
  } catch {
    showToast('❌ Lỗi khi xóa', 'error');
  }
}

// ─── Load embed into builder ──────────────────────────────────────────────────
function loadEmbedFromScript(scriptId, embedName = '') {
  const el = document.getElementById(scriptId);
  if (!el) return;
  try {
    const data = JSON.parse(el.textContent);
    if (embedName && refs.embedName()) {
      refs.embedName().value = embedName;
    }
    loadEmbed(data);
  } catch {
    showToast('❌ Lỗi khi đọc dữ liệu embed', 'error');
  }
}

function loadEmbed(embedData) {
  try {
    const e = typeof embedData === 'string' ? JSON.parse(embedData) : embedData;
    if (refs.color())       refs.color().value       = e.color       || '#5865f2';
    if (refs.authorName())  refs.authorName().value  = e.author?.name || '';
    if (refs.title())       refs.title().value       = e.title       || '';
    if (refs.titleUrl())    refs.titleUrl().value    = e.url         || '';
    if (refs.description()) refs.description().value = e.description  || '';
    if (refs.thumbnail())   refs.thumbnail().value   = e.thumbnail   || '';
    if (refs.image())       refs.image().value       = e.image       || '';
    if (refs.footerText())  refs.footerText().value  = e.footer?.text     || '';
    if (refs.footerIcon())  refs.footerIcon().value  = e.footer?.icon_url || '';

    // Clear and restore fields
    const container = document.getElementById('fields-container');
    if (container) container.innerHTML = '';
    fields = [];
    (e.fields || []).forEach(f => addField(f.name, f.value, f.inline));

    updatePreview();
    window.scrollTo({ top: 0, behavior: 'auto' });
    showToast('📥 Đã tải embed vào editor', 'success');
  } catch {
    showToast('❌ Lỗi khi tải embed', 'error');
  }
}

// ─── Clear builder ────────────────────────────────────────────────────────────
function clearBuilder() {
  if (!confirm('Xóa toàn bộ nội dung editor?')) return;
  ['eb-color','eb-author-name','eb-title','eb-title-url','eb-description',
   'eb-thumbnail','eb-image','eb-footer','eb-footer-icon','eb-name'].forEach(id => {
    const el = document.getElementById(id);
    if (el) el.value = id === 'eb-color' ? '#5865f2' : '';
  });
  fields = [];
  const fc = document.getElementById('fields-container');
  if (fc) fc.innerHTML = '';
  updatePreview();
}

// ─── Send embed to a Discord channel ─────────────────────────────────────────
async function sendEmbedToChannel() {
  const channelId = document.getElementById('send-channel-select')?.value;
  if (!channelId) {
    showToast('⚠️ Vui lòng chọn kênh', 'error');
    document.getElementById('send-channel-select')?.focus();
    return;
  }

  const embedData = getEmbedData();
  const hasContent = embedData.title || embedData.description || embedData.author?.name
                  || (embedData.fields || []).length > 0;

  if (!hasContent) {
    showToast('⚠️ Embed trống! Nhập ít nhất tiêu đề hoặc mô tả', 'error');
    return;
  }

  const btn = document.getElementById('send-embed-btn');
  const original = btn.innerHTML;
  btn.disabled = true;
  btn.innerHTML = '<i class="bi bi-hourglass-split"></i> Đang gửi...';

  try {
    const res = await fetch(`/api/guild/${GUILD_ID}/send-embed`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ channel_id: channelId, embed: embedData }),
    });
    const data = await res.json();

    if (data.ok) {
      // Success state on button
      btn.innerHTML = '<i class="bi bi-check-lg"></i> Đã gửi thành công!';
      btn.style.background = 'var(--success)';
      btn.style.color = 'white';
      showToast('✅ Đã gửi embed vào kênh!', 'success');
      setTimeout(() => {
        btn.innerHTML = original;
        btn.style.background = '';
        btn.style.color = '';
        btn.disabled = false;
      }, 2500);
      return;
    } else {
      showToast(`❌ ${data.error || 'Lỗi không xác định'}`, 'error');
    }
  } catch {
    showToast('❌ Lỗi kết nối đến server', 'error');
  }

  btn.innerHTML = original;
  btn.disabled = false;
}

// ─── Init ─────────────────────────────────────────────────────────────────────
document.addEventListener('DOMContentLoaded', () => {
  if (!document.getElementById('embed-builder')) return;

  // Bind all inputs to updatePreview
  ['eb-color','eb-author-name','eb-title','eb-title-url',
   'eb-description','eb-thumbnail','eb-image','eb-footer','eb-footer-icon']
    .forEach(id => {
      document.getElementById(id)?.addEventListener('input', updatePreview);
    });

  updatePreview();
});


