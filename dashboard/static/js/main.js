/* main.js — General dashboard utilities */

// ─── Auto-dismiss flash messages ──────────────────────────────────────────────
document.querySelectorAll('.alert').forEach(alert => {
  setTimeout(() => {
    alert.style.transition = 'opacity 0.4s ease, transform 0.4s ease';
    alert.style.opacity = '0';
    alert.style.transform = 'translateY(-8px)';
    setTimeout(() => alert.remove(), 400);
  }, 4000);
});

// ─── Module toggle (instant AJAX) ─────────────────────────────────────────────
document.querySelectorAll('.module-toggle').forEach(toggle => {
  let pending = null;
  toggle.addEventListener('change', async function () {
    if (pending !== null) {
      this.checked = pending;
      return;
    }
    const guildId = this.dataset.guild;
    const module  = this.dataset.module;
    const enabled = this.checked;
    const card    = this.closest('.module-card');
    pending = enabled;
    this.disabled = true;

    try {
      const res = await fetch(`/api/guild/${guildId}/modules/${module}`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ enabled }),
      });
      if (!res.ok) throw new Error('Failed');

      // Update card border style
      card.classList.toggle('mod-on',  enabled);
      card.classList.toggle('mod-off', !enabled);

      // Update sidebar status dot if exists
      const dot = document.querySelector(`.nav-dot-${module}`);
      if (dot) {
        dot.classList.toggle('on',  enabled);
        dot.classList.toggle('off', !enabled);
      }

      showToast(enabled ? `✅ ${module} đã bật` : `⚫ ${module} đã tắt`, enabled ? 'success' : 'info');
    } catch (e) {
      this.checked = !enabled; // Revert on error
      showToast('❌ Lỗi khi cập nhật module', 'error');
    } finally {
      pending = null;
      this.disabled = false;
    }
  });
});

// ─── Color swatch sync ────────────────────────────────────────────────────────
document.querySelectorAll('input[type="color"]').forEach(picker => {
  const swatchId = picker.dataset.swatch;
  const display  = picker.dataset.display;
  const swatch   = swatchId ? document.getElementById(swatchId) : picker.parentElement;
  const textEl   = display  ? document.getElementById(display)  : null;

  const update = () => {
    if (swatch) swatch.style.backgroundColor = picker.value;
    if (textEl) textEl.value = picker.value;
  };
  picker.addEventListener('input', update);
  update();
});
document.querySelectorAll('.color-text-input').forEach(input => {
  const pickerId = input.dataset.picker;
  const picker   = document.getElementById(pickerId);
  input.addEventListener('input', () => {
    if (/^#[0-9a-fA-F]{6}$/.test(input.value) && picker) {
      picker.value = input.value;
      const swatch = picker.parentElement;
      if (swatch) swatch.style.backgroundColor = input.value;
    }
  });
});

// ─── Tab system ───────────────────────────────────────────────────────────────
document.querySelectorAll('.tab-btn').forEach(btn => {
  btn.addEventListener('click', () => {
    const target = btn.dataset.tab;
    document.querySelectorAll('.tab-btn').forEach(b => b.classList.remove('active'));
    document.querySelectorAll('.tab-pane').forEach(p => p.classList.remove('active'));
    btn.classList.add('active');
    document.getElementById(target)?.classList.add('active');
  });
});

// ─── Toast notification ───────────────────────────────────────────────────────
function showToast(message, type = 'success') {
  let container = document.getElementById('toast-container');
  if (!container) {
    container = document.createElement('div');
    container.id = 'toast-container';
    Object.assign(container.style, {
      position: 'fixed', bottom: '24px', right: '24px',
      display: 'flex', flexDirection: 'column', gap: '8px', zIndex: '9999',
    });
    document.body.appendChild(container);
  }

  const colors = {
    success: { bg: 'rgba(35,165,90,0.95)',  border: 'rgba(35,165,90,0.4)' },
    error:   { bg: 'rgba(242,63,67,0.95)',  border: 'rgba(242,63,67,0.4)' },
    info:    { bg: 'rgba(88,101,242,0.95)', border: 'rgba(88,101,242,0.4)' },
  };
  const c = colors[type] || colors.info;

  const toast = document.createElement('div');
  toast.textContent = message;
  Object.assign(toast.style, {
    background: c.bg, border: `1px solid ${c.border}`,
    color: 'white', padding: '10px 16px', borderRadius: '8px',
    fontSize: '0.85rem', fontWeight: '600',
    backdropFilter: 'blur(8px)', boxShadow: '0 4px 16px rgba(0,0,0,0.3)',
    opacity: '0', transform: 'translateX(20px)', transition: 'all 0.25s ease',
    maxWidth: '300px',
  });
  container.appendChild(toast);

  requestAnimationFrame(() => {
    toast.style.opacity = '1';
    toast.style.transform = 'translateX(0)';
  });

  setTimeout(() => {
    toast.style.opacity = '0';
    toast.style.transform = 'translateX(20px)';
    setTimeout(() => toast.remove(), 250);
  }, 3000);
}

// ─── Confirm delete ───────────────────────────────────────────────────────────
document.querySelectorAll('[data-confirm]').forEach(el => {
  el.addEventListener('click', e => {
    const msg = el.dataset.confirm || 'Bạn có chắc không?';
    if (!confirm(msg)) e.preventDefault();
  });
});

// ─── Midnight Obsidian Bento Spotlight Effect (Reflow-Free, rAF-throttled) ────
document.querySelectorAll('.bento-card, .stat-card, .fast-card').forEach(card => {
  let rafId = null;
  card.addEventListener('mousemove', e => {
    if (rafId) return;
    rafId = requestAnimationFrame(() => {
      const rect = card.getBoundingClientRect();
      card.style.setProperty('--mouse-x', `${e.clientX - rect.left}px`);
      card.style.setProperty('--mouse-y', `${e.clientY - rect.top}px`);
      rafId = null;
    });
  });
  card.addEventListener('mouseleave', () => {
    if (rafId) {
      cancelAnimationFrame(rafId);
      rafId = null;
    }
  });
});

// Shared presentation only: page handlers still own selection and wrapper.open.
(() => {
  function startPickerPresentation() {
    const pickers = new Map();
    const native = typeof HTMLElement.prototype.showPopover === 'function' &&
      typeof HTMLElement.prototype.hidePopover === 'function';
    if (!native) document.documentElement.classList.add('no-picker-popover');
    let active = null;
    let frame = null;
    let preferred = null;
    const anchorObserver = typeof ResizeObserver === 'function' ? new ResizeObserver(schedule) : null;

    function schedule() {
      if (frame !== null) return;
      frame = requestAnimationFrame(() => {
        frame = null;
        sync();
      });
    }

    function close(item) {
      if (item.wrapper.classList.contains('open')) item.wrapper.classList.remove('open');
      item.display.setAttribute('aria-expanded', 'false');
      if (native && item.dropdown.matches(':popover-open')) item.dropdown.hidePopover();
      if (active === item) {
        active = null;
        anchorObserver?.disconnect();
      }
    }

    function position(item) {
      const { wrapper, display, dropdown } = item;
      const rect = display.getBoundingClientRect();
      const viewport = window.visualViewport;
      const x = viewport?.offsetLeft || 0;
      const y = viewport?.offsetTop || 0;
      const width = viewport?.width || window.innerWidth;
      const height = viewport?.height || window.innerHeight;
      const style = getComputedStyle(display);
      if (!wrapper.isConnected || !display.isConnected || !dropdown.isConnected ||
          !display.getClientRects().length || style.display === 'none' ||
          style.visibility === 'hidden' || style.visibility === 'collapse' ||
          rect.width <= 0 || rect.height <= 0 || rect.bottom <= y ||
          rect.top >= y + height || rect.right <= x || rect.left >= x + width) {
        close(item);
        return false;
      }
      if (!native) return true;
      const below = Math.max(0, y + height - rect.bottom - 8);
      const above = Math.max(0, rect.top - y - 8);
      const up = below < 250 && above > below;
      const maxHeight = Math.min(250, up ? above : below);
      const menuWidth = Math.min(rect.width, Math.max(0, width - 16));
      Object.assign(dropdown.style, {
        position: 'fixed', margin: '0', boxSizing: 'border-box',
        width: `${menuWidth}px`, minWidth: '0', maxWidth: `${Math.max(0, width - 16)}px`,
        left: `${Math.max(x + 8, Math.min(rect.left, x + width - menuWidth - 8))}px`,
        right: 'auto', bottom: 'auto', maxHeight: `${maxHeight}px`,
      });
      const menuHeight = Math.min(dropdown.getBoundingClientRect().height || maxHeight, maxHeight);
      dropdown.style.top = `${Math.max(y + 8, up ? rect.top - menuHeight : rect.bottom)}px`;
      return true;
    }

    function unregister(item) {
      close(item);
      item.display.removeEventListener('keydown', item.keydown);
      item.dropdown.removeEventListener('toggle', item.toggle);
      pickers.delete(item.wrapper);
    }

    function sync() {
      pickers.forEach(item => {
        if (!item.wrapper.isConnected ||
            item.wrapper.querySelector('.custom-select-display') !== item.display ||
            item.wrapper.querySelector('.custom-select-dropdown') !== item.dropdown) unregister(item);
      });
      document.querySelectorAll('.custom-select-wrapper').forEach(wrapper => {
        if (!wrapper.isConnected || pickers.has(wrapper)) return;
        const display = wrapper.querySelector('.custom-select-display');
        const dropdown = wrapper.querySelector('.custom-select-dropdown');
        if (!display || !dropdown) return;
        if (native) dropdown.setAttribute('popover', 'manual');
        if (!display.hasAttribute('tabindex')) display.setAttribute('tabindex', '0');
        const item = { wrapper, display, dropdown };
        item.keydown = event => {
          if (event.target !== display || (event.key !== 'Enter' && event.key !== ' ')) return;
          event.preventDefault();
          if (!event.repeat) display.click();
        };
        item.toggle = () => {
          // toggle is queued by browsers: inspect actual state, not a stale event.
          if (!dropdown.matches(':popover-open') && wrapper.classList.contains('open')) close(item);
        };
        display.addEventListener('keydown', item.keydown);
        if (native) dropdown.addEventListener('toggle', item.toggle);
        pickers.set(wrapper, item);
      });
      let next = preferred && pickers.get(preferred);
      preferred = null;
      if (!next || !next.wrapper.classList.contains('open')) {
        next = null;
        pickers.forEach(item => { if (item.wrapper.classList.contains('open')) next = item; });
      }
      pickers.forEach(item => {
        if (item !== next) close(item);
      });
      if (!next) return;
      if (active !== next) {
        active = next;
        anchorObserver?.observe(next.display);
      }
      if (!position(next)) return;
      next.display.setAttribute('aria-expanded', 'true');
      if (native && !next.dropdown.matches(':popover-open')) {
        next.dropdown.showPopover();
        position(next); // Measure the now-visible panel for upward placement.
      }
    }

    function escape(event) {
      if (event.key !== 'Escape' || !active) return;
      event.preventDefault();
      const display = active.display;
      close(active);
      if (display.isConnected) display.focus();
    }
    const observer = new MutationObserver(records => {
      let relevant = false;
      records.forEach(record => {
        // Ignore our own popup positioning writes; watching every style mutation
        // would otherwise schedule a new frame forever while a menu is open.
        if (record.type === 'attributes' && record.attributeName !== 'class') {
          if (active && (record.target === active.display || record.target.contains(active.display))) relevant = true;
          return;
        }
        relevant = true;
        if (record.type === 'attributes' && pickers.has(record.target) &&
            record.target.classList.contains('open')) preferred = record.target;
      });
      if (relevant) schedule();
    });
    observer.observe(document.documentElement, { subtree: true, childList: true, attributes: true, attributeFilter: ['class', 'style', 'hidden'] });
    document.addEventListener('keydown', escape, true);
    document.addEventListener('scroll', schedule, true);
    window.addEventListener('resize', schedule);
    window.visualViewport?.addEventListener('resize', schedule);
    window.visualViewport?.addEventListener('scroll', schedule);
    function stop() {
      observer.disconnect();
      if (frame !== null) cancelAnimationFrame(frame);
      frame = null;
      pickers.forEach(unregister);
      anchorObserver?.disconnect();
      document.removeEventListener('keydown', escape, true);
      document.removeEventListener('scroll', schedule, true);
      window.removeEventListener('resize', schedule);
      window.visualViewport?.removeEventListener('resize', schedule);
      window.visualViewport?.removeEventListener('scroll', schedule);
      window.removeEventListener('pagehide', stop);
    }
    window.addEventListener('pagehide', stop);
    sync();
  }
  window.addEventListener('pageshow', event => {
    if (event.persisted) startPickerPresentation();
  });
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', startPickerPresentation, { once: true });
  else startPickerPresentation();
})();

