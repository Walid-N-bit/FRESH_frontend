export const PALETTE = [
  "#42d3f5",
  "#7c7cff",
  "#3ddc97",
  "#ffc44d",
  "#ff6685",
  "#f472b6",
  "#a3e635",
  "#fb923c",
  "#22d3ee",
  "#c084fc",
];

function setupCanvas(canvas) {
  if (!canvas) return null;
  const displayHeight = Number(canvas.dataset.displayHeight || canvas.getAttribute("height") || 220);
  canvas.dataset.displayHeight = displayHeight;
  const width = Math.max(0, Math.floor(canvas.clientWidth || canvas.parentElement?.clientWidth || 0));
  if (width < 40) return null;
  const dpr = window.devicePixelRatio || 1;
  canvas.width = Math.round(width * dpr);
  canvas.height = Math.round(displayHeight * dpr);
  canvas.style.height = `${displayHeight}px`;
  const ctx = canvas.getContext("2d");
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, width, displayHeight);
  return { ctx, width, height: displayHeight };
}

function emptyState(ctx, width, height, message) {
  ctx.save();
  ctx.fillStyle = "rgba(142, 162, 196, 0.75)";
  ctx.font = "12px 'Inter', system-ui, sans-serif";
  ctx.textAlign = "center";
  ctx.textBaseline = "middle";
  ctx.fillText(message, width / 2, height / 2);
  ctx.restore();
}

function truncateText(ctx, text, maxWidth) {
  const value = String(text ?? "");
  if (ctx.measureText(value).width <= maxWidth) return value;
  let result = value;
  while (result.length > 1 && ctx.measureText(`${result}…`).width > maxWidth) {
    result = result.slice(0, -1);
  }
  return `${result}…`;
}

function niceMax(value) {
  if (!Number.isFinite(value) || value <= 0) return 1;
  const exponent = Math.floor(Math.log10(value));
  const fraction = value / 10 ** exponent;
  const niceFraction = fraction <= 1 ? 1 : fraction <= 2 ? 2 : fraction <= 5 ? 5 : 10;
  return niceFraction * 10 ** exponent;
}

function drawGrid(ctx, left, right, top, bottom, maxValue, formatter) {
  const steps = 4;
  ctx.save();
  ctx.strokeStyle = "rgba(148, 178, 228, 0.10)";
  ctx.fillStyle = "rgba(142, 162, 196, 0.8)";
  ctx.lineWidth = 1;
  ctx.font = "10px 'Inter', system-ui, sans-serif";
  ctx.textAlign = "right";
  ctx.textBaseline = "middle";
  for (let i = 0; i <= steps; i += 1) {
    const y = bottom - ((bottom - top) * i) / steps;
    ctx.beginPath();
    ctx.moveTo(left, y);
    ctx.lineTo(right, y);
    ctx.stroke();
    const value = (maxValue * i) / steps;
    ctx.fillText(formatter(value), left - 8, y);
  }
  ctx.restore();
}

export function drawBarChart(canvas, { labels = [], series = [], emptyMessage = "No data yet", valueFormatter = (v) => String(Math.round(v)) } = {}) {
  const surface = setupCanvas(canvas);
  if (!surface) return;
  const { ctx, width, height } = surface;
  if (!labels.length || !series.length || series.every((item) => item.values.every((v) => !Number(v)))) {
    emptyState(ctx, width, height, emptyMessage);
    return;
  }

  const left = 48;
  const right = width - 14;
  const top = 34 + series.length * 0;
  const bottom = height - 34;
  const plotWidth = Math.max(10, right - left);
  const plotHeight = Math.max(10, bottom - top);

  const maxValue = niceMax(
    Math.max(...series.flatMap((item) => item.values.map((value) => Number(value) || 0)), 0)
  );
  drawGrid(ctx, left, right, top, bottom, maxValue, valueFormatter);

  // Legend
  let legendX = left;
  ctx.save();
  ctx.font = "10.5px 'Inter', system-ui, sans-serif";
  ctx.textBaseline = "middle";
  for (const item of series) {
    ctx.fillStyle = item.color || PALETTE[0];
    ctx.beginPath();
    ctx.roundRect(legendX, 9, 8, 8, 2);
    ctx.fill();
    ctx.fillStyle = "rgba(201, 214, 237, 0.9)";
    ctx.fillText(item.name, legendX + 12, 13.5);
    legendX += 18 + ctx.measureText(item.name).width + 14;
  }
  ctx.restore();

  const groupWidth = plotWidth / labels.length;
  const barCount = Math.max(1, series.length);
  const barWidth = Math.max(4, Math.min(28, (groupWidth * 0.62) / barCount));
  const groupInner = barWidth * barCount + Math.max(0, barCount - 1) * 3;
  const baseline = bottom;

  labels.forEach((label, labelIndex) => {
    const center = left + groupWidth * (labelIndex + 0.5);
    let x = center - groupInner / 2;
    series.forEach((item) => {
      const value = Number(item.values[labelIndex]) || 0;
      const barHeight = maxValue > 0 ? (value / maxValue) * plotHeight : 0;
      if (barHeight > 0) {
        ctx.save();
        ctx.fillStyle = item.color || PALETTE[0];
        ctx.beginPath();
        ctx.roundRect(x, baseline - barHeight, barWidth, barHeight, Math.min(4, barWidth / 2));
        ctx.fill();
        ctx.restore();
      }
      x += barWidth + 3;
    });

    ctx.save();
    ctx.fillStyle = "rgba(142, 162, 196, 0.9)";
    ctx.font = "10px 'Inter', system-ui, sans-serif";
    ctx.textAlign = "center";
    ctx.textBaseline = "top";
    ctx.fillText(truncateText(ctx, label, groupWidth - 4), center, baseline + 8);
    ctx.restore();
  });
}

export function drawLineChart(canvas, { series = [], emptyMessage = "No data yet", yFormatter = (v) => String(v), xFormatter } = {}) {
  const surface = setupCanvas(canvas);
  if (!surface) return;
  const { ctx, width, height } = surface;
  const usable = series.filter((item) => item.points && item.points.length > 0);
  if (!usable.length) {
    emptyState(ctx, width, height, emptyMessage);
    return;
  }

  const left = 54;
  const right = width - 16;
  const top = 18;
  const bottom = height - 32;
  const plotWidth = Math.max(10, right - left);
  const plotHeight = Math.max(10, bottom - top);

  const allPoints = usable.flatMap((item) => item.points);
  let xMin = Math.min(...allPoints.map((point) => point.x));
  let xMax = Math.max(...allPoints.map((point) => point.x));
  if (xMin === xMax) {
    xMin -= 1000;
    xMax += 1000;
  }
  const yMax = niceMax(Math.max(...allPoints.map((point) => point.y), 0));
  drawGrid(ctx, left, right, top, bottom, yMax, yFormatter);

  const xFor = (x) => left + ((x - xMin) / (xMax - xMin)) * plotWidth;
  const yFor = (y) => bottom - (Math.max(0, y) / (yMax || 1)) * plotHeight;

  ctx.save();
  ctx.beginPath();
  ctx.rect(left, top, plotWidth, plotHeight);
  ctx.clip();
  usable.forEach((item, index) => {
    const color = item.color || PALETTE[index % PALETTE.length];
    const points = [...item.points].sort((a, b) => a.x - b.x);
    ctx.strokeStyle = color;
    ctx.lineWidth = 1.8;
    ctx.lineJoin = "round";
    ctx.beginPath();
    points.forEach((point, pointIndex) => {
      const x = xFor(point.x);
      const y = yFor(point.y);
      if (pointIndex === 0) ctx.moveTo(x, y);
      else ctx.lineTo(x, y);
    });
    ctx.stroke();

    if (points.length > 1) {
      const gradient = ctx.createLinearGradient(0, top, 0, bottom);
      gradient.addColorStop(0, `${color}22`);
      gradient.addColorStop(1, `${color}00`);
      ctx.fillStyle = gradient;
      ctx.beginPath();
      ctx.moveTo(xFor(points[0].x), bottom);
      points.forEach((point) => ctx.lineTo(xFor(point.x), yFor(point.y)));
      ctx.lineTo(xFor(points[points.length - 1].x), bottom);
      ctx.closePath();
      ctx.fill();
    }

    if (points.length <= 80) {
      ctx.fillStyle = color;
      points.forEach((point) => {
        ctx.beginPath();
        ctx.arc(xFor(point.x), yFor(point.y), 2.2, 0, Math.PI * 2);
        ctx.fill();
      });
    }
  });
  ctx.restore();

  // X-axis ticks
  ctx.save();
  ctx.font = "10px 'Inter', system-ui, sans-serif";
  ctx.fillStyle = "rgba(142, 162, 196, 0.8)";
  ctx.textAlign = "center";
  ctx.textBaseline = "top";
  const tickCount = 4;
  for (let i = 0; i <= tickCount; i += 1) {
    const x = xMin + ((xMax - xMin) * i) / tickCount;
    const px = xFor(x);
    const label = xFormatter ? xFormatter(x) : new Date(x).toLocaleTimeString();
    ctx.fillText(label, px, bottom + 8);
  }
  ctx.restore();
}

export function renderLegend(container, series) {
  if (!container) return;
  container.innerHTML = series
    .map(
      (item) =>
        `<span class="legend-item"><span class="legend-swatch" style="background:${item.color}"></span>${item.name}</span>`
    )
    .join("");
}
