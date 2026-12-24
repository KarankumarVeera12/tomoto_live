/* Tomato Live interactive operations & live tracking console */

const CENTER = { lat: 12.9716, lng: 77.5946 };
const RESTAURANT_STORAGE_KEY = "tomato-live.restaurant-auth";
const STEPS = ["PLACED", "ACCEPTED", "READY", "PICKED_UP", "DELIVERED"];

const state = {
  customer: null,
  restaurant: null,
  menuItems: null,
  presetDishes: [],
  riders: [], // { id, token, capacity, lat, lng, offers: [], activeCount: 0 }
  order: null,
  eventSource: null,
  offerPollTimer: null,
  autoDriveTimer: null,
};

const $ = (id) => document.getElementById(id);

function logActivity(msg) {
  const el = $("activityLog");
  const line = document.createElement("div");
  line.className = "log-line";
  const ts = new Date().toLocaleTimeString();
  line.textContent = `[${ts}] ${msg}`;
  el.prepend(line);
}

function setMenuStatus(message, type = "") {
  const status = $("menuStatus");
  status.textContent = message;
  status.className = `small-note ${type}`.trim();
}

function restoreSavedRestaurant() {
  try {
    const raw = localStorage.getItem(RESTAURANT_STORAGE_KEY);
    if (!raw) return;
    const saved = JSON.parse(raw);
    if (typeof saved.restaurantId !== "string" || typeof saved.token !== "string") {
      throw new Error("Saved restaurant login has an invalid format.");
    }
    $("menuRestaurantId").value = saved.restaurantId;
    $("menuRestaurantToken").value = saved.token;
  } catch (error) {
    setMenuStatus(`Could not restore saved login: ${error.message || error}. Enter it again.`, "error");
  }
}

function appendSseLog(type, data) {
  const el = $("sseFeed");
  if (el.textContent.startsWith("Waiting")) el.textContent = "";
  const line = document.createElement("div");
  line.className = "log-line";
  const ts = new Date().toLocaleTimeString();
  const etaStr = data.eta_seconds != null ? ` | ETA: ${data.eta_seconds}s` : "";
  const locStr = data.rider_location
    ? ` | (${data.rider_location.lat.toFixed(4)}, ${data.rider_location.lng.toFixed(4)})`
    : "";
  line.textContent = `[${ts}] ${type}: status=${data.status}${etaStr}${locStr}`;
  el.prepend(line);
}

async function apiFetch(path, { method = "GET", token = null, body = null, headers = {} } = {}) {
  const reqHeaders = { ...headers };
  if (token) reqHeaders["Authorization"] = `Bearer ${token}`;
  if (body !== null && typeof body === "object" && !(body instanceof Uint8Array)) {
    reqHeaders["Content-Type"] = "application/json";
    body = JSON.stringify(body);
  }
  const resp = await fetch(path, { method, headers: reqHeaders, body });
  const text = await resp.text();
  let json = null;
  try {
    json = text ? JSON.parse(text) : null;
  } catch {
    json = { raw: text };
  }
  if (!resp.ok) {
    const errMsg = json?.error?.message || `HTTP ${resp.status}`;
    logActivity(`ERROR ${method} ${path}: ${errMsg}`);
    const error = new Error(errMsg);
    error.status = resp.status;
    throw error;
  }
  return json;
}

function sha256Bytes(bytes) {
  const K = new Uint32Array([
    0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
    0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
    0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
    0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
    0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
    0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
    0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
    0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2,
  ]);
  const H = new Uint32Array([
    0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a,
    0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19,
  ]);
  const bitLen = bytes.length * 8;
  const padLen = ((bytes.length + 9 + 63) >> 6) << 6;
  const padded = new Uint8Array(padLen);
  padded.set(bytes);
  padded[bytes.length] = 0x80;
  const view = new DataView(padded.buffer);
  view.setUint32(padLen - 4, bitLen >>> 0, false);
  view.setUint32(padLen - 8, Math.floor(bitLen / 0x100000000), false);

  const W = new Uint32Array(64);
  const rotr = (x, n) => (x >>> n) | (x << (32 - n));
  for (let offset = 0; offset < padLen; offset += 64) {
    for (let i = 0; i < 16; i++) W[i] = view.getUint32(offset + i * 4, false);
    for (let i = 16; i < 64; i++) {
      const s0 = rotr(W[i - 15], 7) ^ rotr(W[i - 15], 18) ^ (W[i - 15] >>> 3);
      const s1 = rotr(W[i - 2], 17) ^ rotr(W[i - 2], 19) ^ (W[i - 2] >>> 10);
      W[i] = (W[i - 16] + s0 + W[i - 7] + s1) >>> 0;
    }
    let [a, b, c, d, e, f, g, h] = H;
    for (let i = 0; i < 64; i++) {
      const S1 = rotr(e, 6) ^ rotr(e, 11) ^ rotr(e, 25);
      const ch = (e & f) ^ (~e & g);
      const temp1 = (h + S1 + ch + K[i] + W[i]) >>> 0;
      const S0 = rotr(a, 2) ^ rotr(a, 13) ^ rotr(a, 22);
      const maj = (a & b) ^ (a & c) ^ (b & c);
      const temp2 = (S0 + maj) >>> 0;
      h = g; g = f; f = e; e = (d + temp1) >>> 0;
      d = c; c = b; b = a; a = (temp1 + temp2) >>> 0;
    }
    H[0] = (H[0] + a) >>> 0; H[1] = (H[1] + b) >>> 0;
    H[2] = (H[2] + c) >>> 0; H[3] = (H[3] + d) >>> 0;
    H[4] = (H[4] + e) >>> 0; H[5] = (H[5] + f) >>> 0;
    H[6] = (H[6] + g) >>> 0; H[7] = (H[7] + h) >>> 0;
  }
  const out = new Uint8Array(32);
  const outView = new DataView(out.buffer);
  for (let i = 0; i < 8; i++) outView.setUint32(i * 4, H[i], false);
  return out;
}

async function hmacSha256Hex(secret, message) {
  const enc = new TextEncoder();
  if (window.crypto && window.crypto.subtle) {
    const key = await crypto.subtle.importKey(
      "raw",
      enc.encode(secret),
      { name: "HMAC", hash: "SHA-256" },
      false,
      ["sign"]
    );
    const sigBuf = await crypto.subtle.sign("HMAC", key, enc.encode(message));
    return Array.from(new Uint8Array(sigBuf))
      .map((b) => b.toString(16).padStart(2, "0"))
      .join("");
  }
  let keyBytes = enc.encode(secret);
  if (keyBytes.length > 64) keyBytes = sha256Bytes(keyBytes);
  const ipad = new Uint8Array(64).fill(0x36);
  const opad = new Uint8Array(64).fill(0x5c);
  for (let i = 0; i < keyBytes.length; i++) {
    ipad[i] ^= keyBytes[i];
    opad[i] ^= keyBytes[i];
  }
  const msgBytes = enc.encode(message);
  const inner = new Uint8Array(64 + msgBytes.length);
  inner.set(ipad);
  inner.set(msgBytes, 64);
  const innerHash = sha256Bytes(inner);
  const outer = new Uint8Array(64 + 32);
  outer.set(opad);
  outer.set(innerHash, 64);
  return Array.from(sha256Bytes(outer))
    .map((b) => b.toString(16).padStart(2, "0"))
    .join("");
}

/* Map projection centered around CENTER (+/- 0.035 deg) */
function project(lat, lng) {
  const spanLat = 0.045;
  const spanLng = 0.072;
  const x = 400 + ((lng - CENTER.lng) / (spanLng / 2)) * 360;
  const y = 250 - ((lat - CENTER.lat) / (spanLat / 2)) * 215;
  return {
    x: Math.max(24, Math.min(776, x)),
    y: Math.max(24, Math.min(476, y)),
  };
}

function unproject(x, y) {
  const spanLat = 0.045;
  const spanLng = 0.072;
  const lng = CENTER.lng + ((x - 400) / 360) * (spanLng / 2);
  const lat = CENTER.lat - ((y - 250) / 215) * (spanLat / 2);
  return { lat: Number(lat.toFixed(5)), lng: Number(lng.toFixed(5)) };
}

function renderMap() {
  const svg = $("cityMap");
  const parts = [];

  // Subtle street grid
  for (let x = 80; x < 800; x += 80) {
    parts.push(`<line x1="${x}" y1="0" x2="${x}" y2="500" stroke="#1b2232" stroke-width="1"/>`);
  }
  for (let y = 50; y < 500; y += 50) {
    parts.push(`<line x1="0" y1="${y}" x2="800" y2="${y}" stroke="#1b2232" stroke-width="1"/>`);
  }

  // Restaurant pin & dispatch radius circle
  const restCoord = state.restaurant
    ? { lat: state.restaurant.lat, lng: state.restaurant.lng }
    : CENTER;
  const rp = project(restCoord.lat, restCoord.lng);
  parts.push(
    `<circle cx="${rp.x}" cy="${rp.y}" r="145" fill="rgba(245,158,11,0.04)" stroke="rgba(245,158,11,0.28)" stroke-dasharray="5 5"/>`
  );

  // Customer dropoff pin
  const dropLat = parseFloat($("dropoffLat").value) || 12.962;
  const dropLng = parseFloat($("dropoffLng").value) || 77.604;
  const dp = project(dropLat, dropLng);

  // Route lines when order exists
  if (state.order) {
    const assigned = state.riders.find((r) => r.id === state.order.rider_id);
    if (assigned) {
      const ap = project(assigned.lat, assigned.lng);
      if (state.order.status !== "PICKED_UP" && state.order.status !== "DELIVERED") {
        parts.push(`<line x1="${ap.x}" y1="${ap.y}" x2="${rp.x}" y2="${rp.y}" stroke="#10b981" stroke-width="2" stroke-dasharray="6 4"/>`);
      }
      parts.push(`<line x1="${rp.x}" y1="${rp.y}" x2="${dp.x}" y2="${dp.y}" stroke="#ef4444" stroke-width="2" stroke-dasharray="6 4"/>`);
      if (state.order.status === "PICKED_UP") {
        parts.push(`<line x1="${ap.x}" y1="${ap.y}" x2="${dp.x}" y2="${dp.y}" stroke="#10b981" stroke-width="2.5" stroke-dasharray="6 4"/>`);
      }
    }
  }

  // Draw restaurant
  parts.push(
    `<g transform="translate(${rp.x},${rp.y})">
      <circle r="11" fill="#f59e0b" stroke="#0f1117" stroke-width="2"/>
      <text y="-15" text-anchor="middle" fill="#fcd34d" font-size="11" font-weight="700">Restaurant</text>
    </g>`
  );

  // Draw dropoff
  parts.push(
    `<g transform="translate(${dp.x},${dp.y})">
      <circle r="10" fill="#ef4444" stroke="#0f1117" stroke-width="2"/>
      <text y="22" text-anchor="middle" fill="#fca5a5" font-size="11" font-weight="700">Dropoff</text>
    </g>`
  );

  // Draw riders
  state.riders.forEach((r, idx) => {
    const p = project(r.lat, r.lng);
    const isAssigned = state.order && state.order.rider_id === r.id;
    const color = isAssigned ? "#10b981" : "#3b82f6";
    parts.push(
      `<g transform="translate(${p.x},${p.y})">
        <circle r="${isAssigned ? 12 : 9}" fill="${color}" stroke="#0f1117" stroke-width="2"/>
        <text y="-14" text-anchor="middle" fill="#e2e8f0" font-size="11" font-weight="700">R${idx + 1}</text>
      </g>`
    );
  });

  svg.innerHTML = parts.join("");
}

function updateUI() {
  const hasActors = Boolean(state.customer && state.restaurant);
  $("btnPlaceOrder").disabled = !hasActors;
  $("btnRefreshOffers").disabled = state.riders.length === 0;

  if (state.customer) {
    $("custBadge").textContent = `Cust ${state.customer.id.slice(0, 6)}`;
    $("custBadge").className = "pill pill-ok";
  }
  if (state.restaurant) {
    $("restBadge").textContent = `Rest ${state.restaurant.id.slice(0, 6)}`;
    $("restBadge").className = "pill pill-ok";
  }

  const o = state.order;
  if (!o) {
    $("btnPayOrder").disabled = true;
    $("btnMarkReady").disabled = true;
    $("btnCancelOrder").disabled = true;
    $("btnAskSupport").disabled = true;
    $("btnPickUp").disabled = true;
    $("btnDeliver").disabled = true;
    $("btnAutoDrive").disabled = true;
  } else {
    $("activeOrderBox").classList.remove("empty");
    $("activeOrderBox").innerHTML = `
      <div><strong>Order:</strong> <code>${o.id.slice(0, 8)}</code></div>
      <div><strong>Status:</strong> <span class="pill pill-warn">${o.status}</span> &nbsp; <strong>Payment:</strong> ${o.payment_status}</div>
      <div><strong>Total:</strong> ₹${o.total} &nbsp; <strong>Rider:</strong> ${o.rider_id ? `<code>${o.rider_id.slice(0, 8)}</code>` : "Unassigned"}</div>
    `;

    $("btnPayOrder").disabled = o.payment_status === "SUCCEEDED" || o.status === "CANCELLED";
    $("btnMarkReady").disabled = o.status !== "ACCEPTED";
    $("btnCancelOrder").disabled = ["PICKED_UP", "DELIVERED", "CANCELLED"].includes(o.status);
    $("btnAskSupport").disabled = false;

    const hasRider = Boolean(o.rider_id);
    $("assignedRiderBadge").textContent = hasRider ? `Rider ${o.rider_id.slice(0, 6)}` : "Unassigned";
    $("assignedRiderBadge").className = hasRider ? "pill pill-ok" : "pill pill-muted";
    $("btnPickUp").disabled = !(hasRider && o.status === "READY");
    $("btnDeliver").disabled = !(hasRider && o.status === "PICKED_UP");
    $("btnAutoDrive").disabled = !(hasRider && ["READY", "PICKED_UP"].includes(o.status));
    $("liveEta").textContent = o.eta_seconds != null ? `ETA: ${o.eta_seconds}s` : "ETA: —";

    // Stepper highlight
    const idx = STEPS.indexOf(o.status);
    document.querySelectorAll("#orderStepper .step").forEach((el) => {
      const sIdx = STEPS.indexOf(el.dataset.step);
      el.classList.remove("active", "done", "cancelled");
      if (o.status === "CANCELLED") {
        el.classList.add("cancelled");
        return;
      }
      if (sIdx < idx) el.classList.add("done");
      else if (sIdx === idx) el.classList.add("active");
    });
  }

  renderRiders();
  renderMap();
}

function restorePresetDishes() {
  state.menuItems = null;
  $("dishSelect").replaceChildren(
    ...state.presetDishes.map((dish) => new Option(dish.label, dish.value))
  );
}

let lastRidersSnapshot = "";

function renderRiders() {
  const container = $("ridersContainer");
  if (state.riders.length === 0) {
    lastRidersSnapshot = "";
    container.innerHTML = `<div class="empty">Seed the city to spawn riders with capacity = 2.</div>`;
    return;
  }

  const assignedId = state.order ? state.order.rider_id : null;
  const snapshot = JSON.stringify({
    assignedId,
    riders: state.riders.map((r) => ({
      id: r.id,
      lat: r.lat,
      lng: r.lng,
      capacity: r.capacity,
      offers: (r.offers || []).map((o) => `${o.offer_id}:${o.status}`),
    })),
  });
  if (snapshot === lastRidersSnapshot) return;
  lastRidersSnapshot = snapshot;

  container.innerHTML = "";
  state.riders.forEach((r, idx) => {
    const card = document.createElement("div");
    card.className = "rider-card";
    const isAssigned = state.order && state.order.rider_id === r.id;

    let offersHtml = "";
    if (r.offers && r.offers.length > 0) {
      offersHtml = r.offers
        .map(
          (off) => `
        <div class="offer-box">
          <div><strong>Incoming Offer</strong> (${off.distance_km.toFixed(2)} km)</div>
          <div>Order <code>${off.order_id.slice(0, 8)}</code></div>
          <div class="btn-row" style="margin-top:6px;margin-bottom:0;">
            <button class="btn btn-accent btn-sm" onclick="window.acceptOffer('${r.id}','${off.offer_id}')">Accept</button>
            <button class="btn btn-danger btn-sm" onclick="window.rejectOffer('${r.id}','${off.offer_id}')">Reject</button>
          </div>
        </div>`
        )
        .join("");
    }

    card.innerHTML = `
      <div class="rider-top">
        <strong>Rider ${idx + 1} (<code>${r.id.slice(0, 6)}</code>)</strong>
        <span class="pill ${isAssigned ? "pill-ok" : "pill-muted"}">Cap: ${r.capacity}</span>
      </div>
      <div class="rider-coords">GPS: ${r.lat.toFixed(4)}, ${r.lng.toFixed(4)}</div>
      <div class="btn-row" style="margin-bottom:0;">
        <button class="btn btn-ghost btn-sm" onclick="window.pingRider('${r.id}')">Ping GPS</button>
      </div>
      ${offersHtml}
    `;
    container.appendChild(card);
  });
}

async function seedDemo() {
  stopAutoDrive();
  if (state.eventSource) {
    state.eventSource.close();
    state.eventSource = null;
  }
  state.order = null;
  $("activeOrderBox").className = "order-summary empty";
  $("activeOrderBox").textContent = "City seeded! Choose a dish or click the map, then click Place Order.";
  $("sseFeed").textContent = "Waiting for SSE subscription...";
  $("sseStatus").textContent = "Disconnected";
  $("sseStatus").className = "pill pill-muted";
  $("liveEta").textContent = "ETA: —";
  $("assignedRiderBadge").textContent = "Unassigned";
  $("assignedRiderBadge").className = "pill pill-muted";
  $("supportAnswer").textContent = "No support query yet.";
  $("toolTraceDetails").hidden = true;
  $("delayReasonBadge").textContent = "—";
  $("delayReasonBadge").className = "pill pill-muted";
  restorePresetDishes();
  document.querySelectorAll("#orderStepper .step").forEach((el) => {
    el.classList.remove("active", "done", "cancelled");
  });

  const data = await apiFetch("/api/eval/actors", {
    method: "POST",
    body: {
      riders: 3,
      restaurants: 1,
      customers: 1,
      near: CENTER,
      rider_capacity: 2,
    },
  });

  state.customer = data.customers[0];
  state.restaurant = { ...data.restaurants[0], lat: CENTER.lat, lng: CENTER.lng };
  const offsets = [
    { dlat: 0.004, dlng: -0.006 },
    { dlat: -0.008, dlng: 0.009 },
    { dlat: 0.012, dlng: 0.014 },
  ];

  state.riders = data.riders.map((r, i) => ({
    ...r,
    lat: Number((CENTER.lat + offsets[i].dlat).toFixed(5)),
    lng: Number((CENTER.lng + offsets[i].dlng).toFixed(5)),
    offers: [],
  }));

  await Promise.all(
    state.riders.map((r) =>
      apiFetch(`/api/riders/${r.id}/location`, {
        method: "POST",
        token: r.token,
        body: { lat: r.lat, lng: r.lng, speed_mps: 10 },
      })
    )
  );

  logActivity("Seeded 3 riders, 1 restaurant, 1 customer near Bengaluru center.");
  startOfferPolling();
  updateUI();
}

async function loadRestaurantMenu() {
  const restaurantId = $("menuRestaurantId").value.trim();
  const token = $("menuRestaurantToken").value.trim();
  if (!restaurantId || !token) {
    const error = new Error("Enter the restaurant actor_id and access_token first.");
    setMenuStatus(error.message, "error");
    throw error;
  }

  setMenuStatus("Checking restaurant login and loading menu...");
  try {
    const actor = await apiFetch("/api/auth/me", { token });
    if (actor.role !== "restaurant" || actor.actor_id !== restaurantId) {
      throw new Error("The token must belong to this restaurant actor_id.");
    }

    const items = await apiFetch(`/api/restaurants/${encodeURIComponent(restaurantId)}/menu`);
    if (items.length === 0) {
      throw new Error("This restaurant has no available menu items yet.");
    }

    state.menuItems = items;
    state.restaurant = {
      id: restaurantId,
      token,
      lat: state.restaurant?.lat ?? CENTER.lat,
      lng: state.restaurant?.lng ?? CENTER.lng,
    };
    $("dishSelect").replaceChildren(
      ...items.map((item) => new Option(`${item.name} (₹${item.price})`, item.id))
    );
    if ($("rememberRestaurant").checked) {
      try {
        localStorage.setItem(
          RESTAURANT_STORAGE_KEY,
          JSON.stringify({ restaurantId, token })
        );
        setMenuStatus(`Loaded ${items.length} menu item(s). Restaurant login saved on this device.`);
      } catch (error) {
        setMenuStatus(`Menu loaded, but login could not be saved: ${error.message || error}`, "error");
      }
    } else {
      localStorage.removeItem(RESTAURANT_STORAGE_KEY);
      setMenuStatus(`Loaded ${items.length} menu item(s). Login was not saved.`);
    }
    logActivity(`Loaded ${items.length} menu item(s) from restaurant ${restaurantId.slice(0, 6)}.`);
    updateUI();
  } catch (error) {
    if (error.status === 401) {
      try {
        localStorage.removeItem(RESTAURANT_STORAGE_KEY);
      } catch (storageError) {
        logActivity(`Could not clear expired saved login: ${storageError.message || storageError}`);
      }
    }
    setMenuStatus(error.message || "Could not load this restaurant menu.", "error");
    throw error;
  }
}

function forgetSavedRestaurant() {
  try {
    localStorage.removeItem(RESTAURANT_STORAGE_KEY);
  } catch (error) {
    setMenuStatus(`Could not remove saved login: ${error.message || error}`, "error");
    throw error;
  }
  $("menuRestaurantId").value = "";
  $("menuRestaurantToken").value = "";
  state.menuItems = null;
  if (state.restaurant) state.restaurant.token = null;
  restorePresetDishes();
  setMenuStatus("Saved restaurant login forgotten on this device.");
}

async function placeOrder() {
  const selectedMenuItem = state.menuItems?.find((item) => item.id === $("dishSelect").value);
  const [presetName, presetPrice] = $("dishSelect").value.split("|");
  const name = selectedMenuItem?.name || presetName;
  const price = selectedMenuItem ? selectedMenuItem.price : parseFloat(presetPrice);
  const qty = parseInt($("qtyInput").value, 10) || 1;
  const delivery_lat = parseFloat($("dropoffLat").value);
  const delivery_lng = parseFloat($("dropoffLng").value);
  const idemKey = `ui-${Date.now()}-${Math.random().toString(16).slice(2, 8)}`;

  const order = await apiFetch("/api/orders", {
    method: "POST",
    token: state.customer.token,
    headers: { "Idempotency-Key": idemKey },
    body: {
      restaurant_id: state.restaurant.id,
      items: [{
        name,
        quantity: qty,
        price,
        ...(selectedMenuItem ? { menu_item_id: selectedMenuItem.id } : {}),
      }],
      delivery_lat,
      delivery_lng,
    },
  });

  state.order = order;
  logActivity(`Order ${order.id.slice(0, 8)} PLACED (₹${order.total})`);
  connectSse(order.id);
  updateUI();
}

async function payOrder() {
  const o = state.order;
  const res = await apiFetch("/api/payments/mock-success", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ order_id: o.id }),
  });

  logActivity(`Payment webhook succeeded → order is ${res.order_status}`);
  await refreshActiveOrder();
}

async function refreshActiveOrder() {
  if (!state.order || !state.customer) return;
  state.order = await apiFetch(`/api/orders/${state.order.id}`, {
    token: state.customer.token,
  });
  updateUI();
}

async function updateOrderStatus(status, token) {
  const o = await apiFetch(`/api/orders/${state.order.id}/status`, {
    method: "POST",
    token,
    body: { status },
  });
  state.order = o;
  logActivity(`Order transitioned → ${o.status}`);
  if (o.status === "DELIVERED" || o.status === "CANCELLED") stopAutoDrive();
  await pollAllOffers();
  updateUI();
}

async function pollAllOffers() {
  if (state.riders.length === 0) return;
  await Promise.all(
    state.riders.map(async (r) => {
      try {
        const res = await apiFetch(`/api/riders/${r.id}/offers`, { token: r.token });
        r.offers = res.offers || [];
      } catch {
        r.offers = [];
      }
    })
  );
  renderRiders();
}

function startOfferPolling() {
  if (state.offerPollTimer) clearInterval(state.offerPollTimer);
  state.offerPollTimer = setInterval(pollAllOffers, 1200);
}

window.acceptOffer = async (riderId, offerId) => {
  const rider = state.riders.find((r) => r.id === riderId);
  if (!rider) return;
  const res = await apiFetch(`/api/riders/${riderId}/offers/${offerId}/accept`, {
    method: "POST",
    token: rider.token,
  });
  logActivity(`Rider ${riderId.slice(0, 6)} ACCEPTED order ${res.order_id.slice(0, 8)} (ETA ${res.eta_seconds}s)`);
  await pollAllOffers();
  await refreshActiveOrder();
};

window.rejectOffer = async (riderId, offerId) => {
  const rider = state.riders.find((r) => r.id === riderId);
  if (!rider) return;
  await apiFetch(`/api/riders/${riderId}/offers/${offerId}/reject`, {
    method: "POST",
    token: rider.token,
  });
  logActivity(`Rider ${riderId.slice(0, 6)} REJECTED offer → re-dispatching`);
  await pollAllOffers();
};

window.pingRider = async (riderId) => {
  const rider = state.riders.find((r) => r.id === riderId);
  if (!rider) return;
  await apiFetch(`/api/riders/${riderId}/location`, {
    method: "POST",
    token: rider.token,
    body: { lat: rider.lat, lng: rider.lng, speed_mps: 10 },
  });
  logActivity(`GPS ping sent for Rider ${riderId.slice(0, 6)}`);
};

function connectSse(orderId) {
  if (state.eventSource) {
    state.eventSource.close();
  }
  $("sseFeed").textContent = "";
  const url = `/api/orders/${orderId}/track?token=${encodeURIComponent(state.customer.token)}`;
  const es = new EventSource(url);
  state.eventSource = es;

  es.onopen = () => {
    $("sseStatus").textContent = "Live SSE Connected";
    $("sseStatus").className = "pill pill-ok";
  };

  const handleEvent = (evName) => (e) => {
    const data = JSON.parse(e.data);
    appendSseLog(evName, data);
    if (data.eta_seconds != null) {
      $("liveEta").textContent = `ETA: ${data.eta_seconds}s`;
    }
    if (state.order && data.order_id === state.order.id) {
      state.order.status = data.status;
      if (data.rider_id) state.order.rider_id = data.rider_id;
      if (data.eta_seconds != null) state.order.eta_seconds = data.eta_seconds;
      updateUI();
    }
    if (data.status === "DELIVERED" || data.status === "CANCELLED") {
      es.close();
      $("sseStatus").textContent = `Stream Closed (${data.status})`;
      $("sseStatus").className = "pill pill-muted";
    }
  };

  ["state", "order_status_updated", "rider_assigned", "rider_location"].forEach((name) => {
    es.addEventListener(name, handleEvent(name));
  });

  es.onerror = () => {
    if (es.readyState === EventSource.CLOSED) return;
    $("sseStatus").textContent = "Reconnecting...";
    $("sseStatus").className = "pill pill-warn";
  };
}

function toggleAutoDrive() {
  if (state.autoDriveTimer) {
    stopAutoDrive();
    return;
  }
  $("btnAutoDrive").textContent = "Stop Live GPS Auto-Drive";
  $("btnAutoDrive").className = "btn btn-danger";

  state.autoDriveTimer = setInterval(async () => {
    if (!state.order || !state.order.rider_id) return;
    const rider = state.riders.find((r) => r.id === state.order.rider_id);
    if (!rider) return;

    const target =
      state.order.status === "PICKED_UP"
        ? { lat: state.order.delivery_lat, lng: state.order.delivery_lng }
        : { lat: state.order.pickup_lat, lng: state.order.pickup_lng };

    const dLat = target.lat - rider.lat;
    const dLng = target.lng - rider.lng;
    const dist = Math.hypot(dLat, dLng);

    if (dist > 0.0005) {
      const step = Math.min(1, 0.0022 / dist);
      rider.lat = Number((rider.lat + dLat * step).toFixed(5));
      rider.lng = Number((rider.lng + dLng * step).toFixed(5));
    }

    await apiFetch(`/api/riders/${rider.id}/location`, {
      method: "POST",
      token: rider.token,
      body: { lat: rider.lat, lng: rider.lng, speed_mps: 11.5 },
    });
    renderMap();
    renderRiders();
  }, 2000);
}

function stopAutoDrive() {
  if (state.autoDriveTimer) {
    clearInterval(state.autoDriveTimer);
    state.autoDriveTimer = null;
  }
  $("btnAutoDrive").textContent = "Start Live GPS Auto-Drive (2s pings)";
  $("btnAutoDrive").className = "btn btn-ghost";
}

async function askSupport() {
  if (!state.order) return;
  const question = $("supportQuestion").value.trim() || "Where is my order?";
  const res = await apiFetch("/api/support/ask", {
    method: "POST",
    token: state.customer.token,
    body: { order_id: state.order.id, question },
  });
  $("delayReasonBadge").textContent = res.delay_reason;
  $("delayReasonBadge").className =
    res.delay_reason === "ON_TIME" ? "pill pill-ok" : "pill pill-warn";
  $("supportAnswer").textContent = res.answer;
  $("toolTracePre").textContent = JSON.stringify(res.tool_calls, null, 2);
  $("toolTraceDetails").hidden = false;
  logActivity(`AI Support classified delay_reason=${res.delay_reason}`);
}

function safeAction(fn) {
  return async (...args) => {
    try {
      await fn(...args);
    } catch (err) {
      logActivity(`Action failed: ${err.message || err}`);
    }
  };
}

async function init() {
  restoreSavedRestaurant();
  const hasSavedRestaurant =
    Boolean($("menuRestaurantId").value.trim() && $("menuRestaurantToken").value.trim());
  state.presetDishes = Array.from($("dishSelect").options).map((option) => ({
    value: option.value,
    label: option.textContent,
  }));

  try {
    await apiFetch("/health");
    $("healthBadge").textContent = "API Online";
    $("healthBadge").className = "pill pill-ok";
  } catch {
    $("healthBadge").textContent = "API Offline";
    $("healthBadge").className = "pill pill-red";
  }

  $("btnSeedDemo").addEventListener("click", safeAction(seedDemo));
  $("btnLoadMenu").addEventListener("click", safeAction(loadRestaurantMenu));
  $("btnForgetRestaurant").addEventListener("click", safeAction(forgetSavedRestaurant));
  $("rememberRestaurant").addEventListener("change", () => {
    if (!$("rememberRestaurant").checked) {
      try {
        localStorage.removeItem(RESTAURANT_STORAGE_KEY);
      } catch (error) {
        setMenuStatus(`Could not remove saved login: ${error.message || error}`, "error");
      }
    }
  });
  $("btnPlaceOrder").addEventListener("click", safeAction(placeOrder));
  $("btnPayOrder").addEventListener("click", safeAction(payOrder));
  $("btnMarkReady").addEventListener("click", safeAction(() => updateOrderStatus("READY", state.restaurant.token)));
  $("btnCancelOrder").addEventListener("click", safeAction(() => updateOrderStatus("CANCELLED", state.customer.token)));
  $("btnPickUp").addEventListener("click", safeAction(() => {
    const r = state.riders.find((x) => x.id === state.order.rider_id);
    if (r) return updateOrderStatus("PICKED_UP", r.token);
  }));
  $("btnDeliver").addEventListener("click", safeAction(() => {
    const r = state.riders.find((x) => x.id === state.order.rider_id);
    if (r) return updateOrderStatus("DELIVERED", r.token);
  }));
  $("btnAutoDrive").addEventListener("click", toggleAutoDrive);
  $("btnRefreshOffers").addEventListener("click", safeAction(pollAllOffers));
  $("btnAskSupport").addEventListener("click", safeAction(askSupport));
  $("btnClearLog").addEventListener("click", () => ($("activityLog").innerHTML = ""));

  document.querySelectorAll(".quick-ask").forEach((btn) => {
    btn.addEventListener("click", safeAction(async () => {
      $("supportQuestion").value = btn.dataset.q;
      if (state.order) await askSupport();
    }));
  });

  $("cityMap").addEventListener("click", (ev) => {
    const svg = $("cityMap");
    const rect = svg.getBoundingClientRect();
    const x = ((ev.clientX - rect.left) / rect.width) * 800;
    const y = ((ev.clientY - rect.top) / rect.height) * 500;
    const coords = unproject(x, y);
    $("dropoffLat").value = coords.lat;
    $("dropoffLng").value = coords.lng;
    renderMap();
  });

  $("dropoffLat").addEventListener("change", renderMap);
  $("dropoffLng").addEventListener("change", renderMap);

  renderMap();
  // Auto-seed demo actors on initial load so all controls are immediately usable
  try {
    await seedDemo();
  } catch (err) {
    logActivity(`Initial auto-seed skipped: ${err.message || err}`);
  }

  if (hasSavedRestaurant) {
    try {
      await loadRestaurantMenu();
    } catch (err) {
      logActivity(`Could not restore restaurant menu: ${err.message || err}`);
    }
  }
}

init();
