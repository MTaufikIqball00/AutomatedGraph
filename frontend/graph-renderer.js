/**
 * Interactive SVG Knowledge Graph Explorer Renderer
 * Supports zoom-to-cursor, viewBox-scaled drag pan, directional curved parallel/self-loop paths,
 * optional edge labels, 1-hop / 2-hop focus mode, multi-hop path highlighting, and keyboard accessibility.
 */
import { ENTITY_PALETTE } from "./ui-components.js";

const SVG_NS = "http://www.w3.org/2000/svg";
const VB_WIDTH = 880;
const VB_HEIGHT = 540;

export class InteractiveGraphRenderer {
  constructor(svgElement, { onSelectNode, onSelectEdge, onClearSelection } = {}) {
    this.svg = svgElement;
    this.onSelectNode = onSelectNode;
    this.onSelectEdge = onSelectEdge;
    this.onClearSelection = onClearSelection;

    this.nodes = [];
    this.edges = [];
    this.selectedNodeId = null;
    this.selectedEdgeId = null;
    this.highlightedPathNodeIds = new Set();
    this.highlightedPathEdgeIds = new Set();
    this.pathNodeOrder = new Map();
    this.showEdgeLabels = false;
    this.focusDepth = 1;

    // Viewport transform state in SVG viewBox coordinates
    this.scale = 1;
    this.translateX = 0;
    this.translateY = 0;
    this.isDragging = false;
    this.dragMoved = false;
    this.dragStartClientX = 0;
    this.dragStartClientY = 0;
    this.dragStartTx = 0;
    this.dragStartTy = 0;

    this.viewportGroup = null;
    this._bindViewportEvents();
  }

  _clientDeltaToSvg(dxClient, dyClient) {
    const rect = this.svg.getBoundingClientRect();
    const scaleX = rect.width > 0 ? VB_WIDTH / rect.width : 1;
    const scaleY = rect.height > 0 ? VB_HEIGHT / rect.height : 1;
    return { dx: dxClient * scaleX, dy: dyClient * scaleY };
  }

  _clientPointToSvg(clientX, clientY) {
    const rect = this.svg.getBoundingClientRect();
    if (!rect.width || !rect.height) {
      return { x: VB_WIDTH / 2, y: VB_HEIGHT / 2 };
    }
    return {
      x: ((clientX - rect.left) / rect.width) * VB_WIDTH,
      y: ((clientY - rect.top) / rect.height) * VB_HEIGHT,
    };
  }

  _bindViewportEvents() {
    this.svg.addEventListener("pointerdown", (e) => {
      if (e.button !== undefined && e.button !== 0 && e.pointerType === "mouse") return;
      if (e.target !== this.svg) return;
      this.isDragging = true;
      this.dragMoved = false;
      this.dragStartClientX = e.clientX;
      this.dragStartClientY = e.clientY;
      this.dragStartTx = this.translateX;
      this.dragStartTy = this.translateY;
      this.svg.classList.add("cursor-grabbing");
    });

    window.addEventListener("pointermove", (e) => {
      if (!this.isDragging) return;
      const rawDx = e.clientX - this.dragStartClientX;
      const rawDy = e.clientY - this.dragStartClientY;
      if (Math.hypot(rawDx, rawDy) > 4) {
        this.dragMoved = true;
      }
      const { dx, dy } = this._clientDeltaToSvg(rawDx, rawDy);
      this.translateX = this.dragStartTx + dx;
      this.translateY = this.dragStartTy + dy;
      this._applyTransform();
    });

    const endDrag = (e) => {
      if (!this.isDragging) return;
      const wasClick = !this.dragMoved && e.target === this.svg;
      this.isDragging = false;
      this.dragMoved = false;
      this.svg.classList.remove("cursor-grabbing");
      if (wasClick && (this.selectedNodeId || this.selectedEdgeId)) {
        this.selectedNodeId = null;
        this.selectedEdgeId = null;
        this.render(this.nodes, this.edges);
        if (this.onClearSelection) this.onClearSelection();
      }
    };

    window.addEventListener("pointerup", endDrag);
    window.addEventListener("pointercancel", endDrag);

    this.svg.addEventListener(
      "wheel",
      (e) => {
        e.preventDefault();
        const factor = e.deltaY < 0 ? 1.12 : 0.89;
        const pt = this._clientPointToSvg(e.clientX, e.clientY);
        this.zoomBy(factor, pt.x, pt.y);
      },
      { passive: false }
    );
  }

  zoomBy(factor, anchorX = VB_WIDTH / 2, anchorY = VB_HEIGHT / 2) {
    const prevScale = this.scale;
    const nextScale = Math.min(2.8, Math.max(0.45, prevScale * factor));
    if (Math.abs(nextScale - prevScale) < 1e-4) return;
    const worldX = (anchorX - this.translateX) / prevScale;
    const worldY = (anchorY - this.translateY) / prevScale;
    this.scale = nextScale;
    this.translateX = anchorX - worldX * nextScale;
    this.translateY = anchorY - worldY * nextScale;
    this._applyTransform();
  }

  resetViewport() {
    this.scale = 1;
    this.translateX = 0;
    this.translateY = 0;
    this._applyTransform();
  }

  setShowEdgeLabels(flag) {
    this.showEdgeLabels = Boolean(flag);
    this.render(this.nodes, this.edges);
  }

  setFocusDepth(depth) {
    this.focusDepth = Number(depth) === 2 ? 2 : 1;
    if (this.selectedNodeId) {
      this.render(this.nodes, this.edges);
    }
  }

  setHighlightedPath(nodeIds = [], edgeIds = []) {
    this.highlightedPathNodeIds = new Set(nodeIds);
    this.highlightedPathEdgeIds = new Set(edgeIds);
    this.pathNodeOrder = new Map(nodeIds.map((id, idx) => [id, idx + 1]));
    this.selectedNodeId = null;
    this.selectedEdgeId = null;
    this.render(this.nodes, this.edges);
  }

  clearHighlightedPath(shouldRender = true) {
    this.highlightedPathNodeIds = new Set();
    this.highlightedPathEdgeIds = new Set();
    this.pathNodeOrder = new Map();
    if (shouldRender) {
      this.render(this.nodes, this.edges);
    }
  }

  _applyTransform() {
    if (this.viewportGroup) {
      this.viewportGroup.setAttribute(
        "transform",
        `translate(${this.translateX.toFixed(2)}, ${this.translateY.toFixed(2)}) scale(${this.scale.toFixed(4)})`
      );
    }
  }

  _computePositions(nodes) {
    const cx = VB_WIDTH / 2;
    const cy = VB_HEIGHT / 2;
    const posMap = {};
    const total = nodes.length;

    if (total === 1) {
      posMap[nodes[0].entity_id] = { x: cx, y: cy, node: nodes[0] };
      return posMap;
    }

    if (total <= 4) {
      const rx = (VB_WIDTH / 2 - 90) * 0.44;
      const ry = (VB_HEIGHT / 2 - 70) * 0.46;
      nodes.forEach((node, idx) => {
        const angle = -Math.PI / 2 + (2 * Math.PI * idx) / total;
        posMap[node.entity_id] = {
          x: Math.round(cx + rx * Math.cos(angle)),
          y: Math.round(cy + ry * Math.sin(angle)),
          node,
        };
      });
      return posMap;
    }

    nodes.forEach((node, idx) => {
      if (idx === 0) {
        posMap[node.entity_id] = { x: cx, y: cy, node };
        return;
      }
      let ringRatio = 0.88;
      let ringItems = 1;
      let localIdx = 0;
      let angleOffset = 0;

      if (idx < 9) {
        ringRatio = 0.37;
        ringItems = Math.min(8, total - 1);
        localIdx = idx - 1;
        angleOffset = -Math.PI / 2;
      } else if (idx < 24) {
        ringRatio = 0.65;
        ringItems = Math.min(15, total - 9);
        localIdx = idx - 9;
        angleOffset = 0.22;
      } else if (total <= 44) {
        ringRatio = 0.89;
        ringItems = Math.max(1, total - 24);
        localIdx = idx - 24;
        angleOffset = 0.45;
      } else {
        const remaining = total - 24;
        const innerOuterCount = Math.ceil(remaining / 2);
        const outerIdx = idx - 24;
        if (outerIdx < innerOuterCount) {
          ringRatio = 0.80;
          ringItems = innerOuterCount;
          localIdx = outerIdx;
          angleOffset = 0.15;
        } else {
          ringRatio = 0.96;
          ringItems = Math.max(1, remaining - innerOuterCount);
          localIdx = outerIdx - innerOuterCount;
          angleOffset = 0.55;
        }
      }

      const angle = angleOffset + (2 * Math.PI * localIdx) / Math.max(1, ringItems);
      const rx = (VB_WIDTH / 2 - 74) * ringRatio;
      const ry = (VB_HEIGHT / 2 - 58) * ringRatio;
      posMap[node.entity_id] = {
        x: Math.round(cx + rx * Math.cos(angle)),
        y: Math.round(cy + ry * Math.sin(angle)),
        node,
      };
    });

    return posMap;
  }

  _computeNeighborhood(edges, rootId, depth) {
    const visited = new Set([rootId]);
    const activeEdgeIds = new Set();
    let frontier = [rootId];
    for (let hop = 0; hop < depth; hop += 1) {
      const nextFrontier = [];
      edges.forEach((e) => {
        const srcIn = frontier.includes(e.source_id);
        const tgtIn = frontier.includes(e.target_id);
        if (srcIn || tgtIn) {
          activeEdgeIds.add(e.edge_id);
          const other = srcIn ? e.target_id : e.source_id;
          if (!visited.has(other)) {
            visited.add(other);
            nextFrontier.push(other);
          }
        }
      });
      frontier = nextFrontier;
      if (!frontier.length) break;
    }
    return { visited, activeEdgeIds };
  }

  render(nodes = [], edges = []) {
    const activeEl = document.activeElement;
    const focusedNodeId =
      activeEl && this.svg.contains(activeEl) ? activeEl.getAttribute("data-node-id") : null;
    const focusedEdgeId =
      activeEl && this.svg.contains(activeEl) ? activeEl.getAttribute("data-edge-id") : null;

    this.nodes = nodes;
    this.edges = edges;
    this.svg.innerHTML = "";

    if (!nodes.length) {
      const emptyText = document.createElementNS(SVG_NS, "text");
      emptyText.setAttribute("x", String(VB_WIDTH / 2));
      emptyText.setAttribute("y", String(VB_HEIGHT / 2));
      emptyText.setAttribute("text-anchor", "middle");
      emptyText.setAttribute("fill", "#64748b");
      emptyText.setAttribute("font-size", "13");
      emptyText.textContent =
        "No graph entities match the active filter in this tenant scope.";
      this.svg.appendChild(emptyText);
      return;
    }

    // 1. Define directional arrow markers with userSpaceOnUse scaling for clean tips
    const defs = document.createElementNS(SVG_NS, "defs");
    defs.innerHTML = `
      <marker id="arrow-explicit" markerUnits="userSpaceOnUse" viewBox="0 0 10 10" refX="8.5" refY="5" markerWidth="7" markerHeight="7" orient="auto">
        <path d="M 0 1.5 L 9.5 5 L 0 8.5 z" fill="#64748b"></path>
      </marker>
      <marker id="arrow-inferred" markerUnits="userSpaceOnUse" viewBox="0 0 10 10" refX="8.5" refY="5" markerWidth="7" markerHeight="7" orient="auto">
        <path d="M 0 1.5 L 9.5 5 L 0 8.5 z" fill="#a855f7"></path>
      </marker>
      <marker id="arrow-active" markerUnits="userSpaceOnUse" viewBox="0 0 10 10" refX="8.5" refY="5" markerWidth="8" markerHeight="8" orient="auto">
        <path d="M 0 1.5 L 9.5 5 L 0 8.5 z" fill="#3b82f6"></path>
      </marker>
      <marker id="arrow-path" markerUnits="userSpaceOnUse" viewBox="0 0 10 10" refX="8.5" refY="5" markerWidth="9" markerHeight="9" orient="auto">
        <path d="M 0 1.5 L 9.5 5 L 0 8.5 z" fill="#10b981"></path>
      </marker>
    `;
    this.svg.appendChild(defs);

    const viewport = document.createElementNS(SVG_NS, "g");
    this.viewportGroup = viewport;
    this._applyTransform();
    this.svg.appendChild(viewport);

    // 2. Compute layout & per-node visual radii
    const posMap = this._computePositions(nodes);
    const radiusMap = {};
    nodes.forEach((n) => {
      radiusMap[n.entity_id] = Math.min(18, Math.max(9, 8 + (n.degree || 0) * 1.25));
    });

    // Identify 1-hop or 2-hop neighbors when a node is focused
    let neighborIds = new Set();
    let neighborEdgeIds = new Set();
    if (this.selectedNodeId) {
      const nh = this._computeNeighborhood(edges, this.selectedNodeId, this.focusDepth);
      neighborIds = nh.visited;
      neighborEdgeIds = nh.activeEdgeIds;
    }

    const isPathActive = this.highlightedPathNodeIds.size > 0;

    // Group edges by undirected node pair to curve parallel relationships cleanly
    const pairBuckets = new Map();
    edges.forEach((edge) => {
      const a = String(edge.source_id);
      const b = String(edge.target_id);
      const key = a <= b ? `${a}::${b}` : `${b}::${a}`;
      if (!pairBuckets.has(key)) pairBuckets.set(key, []);
      pairBuckets.get(key).push(edge);
    });

    // 3. Render Edges as SVG <path> with generous transparent click hit-targets
    edges.forEach((edge) => {
      const src = posMap[edge.source_id];
      const tgt = posMap[edge.target_id];
      if (!src || !tgt) return;

      const isEdgeSelected = this.selectedEdgeId === edge.edge_id;
      const isEdgeInPath = this.highlightedPathEdgeIds.has(edge.edge_id);
      const isConnectedToSelectedNode =
        this.selectedNodeId && neighborEdgeIds.has(edge.edge_id);
      const isDimmed =
        (isPathActive && !isEdgeInPath && !isEdgeSelected && !isConnectedToSelectedNode) ||
        (this.selectedNodeId && !isConnectedToSelectedNode) ||
        (this.selectedEdgeId && !isEdgeSelected);

      const edgeGroup = document.createElementNS(SVG_NS, "g");
      edgeGroup.setAttribute("class", "cursor-pointer focus:outline-none");
      edgeGroup.setAttribute("tabindex", "0");
      edgeGroup.setAttribute("role", "button");
      edgeGroup.setAttribute("data-edge-id", edge.edge_id);
      edgeGroup.setAttribute(
        "aria-label",
        `Relationship ${edge.source_name} ${edge.relationship_type} ${edge.target_name}`
      );

      let pathD = "";
      let labelX = Math.round((src.x + tgt.x) / 2);
      let labelY = Math.round((src.y + tgt.y) / 2 - 4);
      const rSrc = radiusMap[edge.source_id] || 10;
      const rTgt = radiusMap[edge.target_id] || 10;

      if (edge.source_id === edge.target_id) {
        // Self-loop arc above the node
        const sx = src.x - rSrc * 0.5;
        const sy = src.y - rSrc * 0.85;
        const ex = src.x + rSrc * 0.65;
        const ey = src.y - rSrc - 4;
        pathD = `M ${sx.toFixed(1)} ${sy.toFixed(1)} C ${(src.x - 28).toFixed(1)} ${(src.y - 44).toFixed(1)}, ${(src.x + 28).toFixed(1)} ${(src.y - 44).toFixed(1)}, ${ex.toFixed(1)} ${ey.toFixed(1)}`;
        labelX = src.x;
        labelY = src.y - rSrc - 26;
      } else {
        const a = String(edge.source_id);
        const b = String(edge.target_id);
        const key = a <= b ? `${a}::${b}` : `${b}::${a}`;
        const siblings = pairBuckets.get(key) || [edge];
        const slotIdx = siblings.indexOf(edge);
        const count = siblings.length;

        let curveOffset = 0;
        if (count > 1) {
          const centered = slotIdx - (count - 1) / 2;
          curveOffset = centered * 28;
        }
        // Flip normal consistently based on sorted direction so parallel edges never overlap
        const dirSign = a <= b ? 1 : -1;
        const signedOffset = curveOffset * dirSign;

        const dx = tgt.x - src.x;
        const dy = tgt.y - src.y;
        const dist = Math.hypot(dx, dy) || 1;
        const ux = dx / dist;
        const uy = dy / dist;
        const nx = -uy;
        const ny = ux;

        const midX = (src.x + tgt.x) / 2 + nx * signedOffset;
        const midY = (src.y + tgt.y) / 2 + ny * signedOffset;

        // Trim start/end cleanly on node circle boundaries so arrows meet target perimeter
        const endRefX = signedOffset !== 0 ? midX : src.x;
        const endRefY = signedOffset !== 0 ? midY : src.y;
        const edx = tgt.x - endRefX;
        const edy = tgt.y - endRefY;
        const edist = Math.hypot(edx, edy) || 1;

        const sx = src.x + ux * (rSrc + 2);
        const sy = src.y + uy * (rSrc + 2);
        const ex = tgt.x - (edx / edist) * (rTgt + 5);
        const ey = tgt.y - (edy / edist) * (rTgt + 5);

        if (Math.abs(signedOffset) < 1) {
          pathD = `M ${sx.toFixed(1)} ${sy.toFixed(1)} L ${ex.toFixed(1)} ${ey.toFixed(1)}`;
          labelX = Math.round((sx + ex) / 2);
          labelY = Math.round((sy + ey) / 2 - 5);
        } else {
          pathD = `M ${sx.toFixed(1)} ${sy.toFixed(1)} Q ${midX.toFixed(1)} ${midY.toFixed(1)} ${ex.toFixed(1)} ${ey.toFixed(1)}`;
          labelX = Math.round(0.25 * sx + 0.5 * midX + 0.25 * ex);
          labelY = Math.round(0.25 * sy + 0.5 * midY + 0.25 * ey - 4);
        }
      }

      const hitPath = document.createElementNS(SVG_NS, "path");
      hitPath.setAttribute("d", pathD);
      hitPath.setAttribute("fill", "none");
      hitPath.setAttribute("stroke", "transparent");
      hitPath.setAttribute("stroke-width", "14");
      edgeGroup.appendChild(hitPath);

      const visiblePath = document.createElementNS(SVG_NS, "path");
      visiblePath.setAttribute("d", pathD);
      visiblePath.setAttribute("fill", "none");

      const strokeColor = isEdgeInPath
        ? "#10b981"
        : isEdgeSelected || isConnectedToSelectedNode
        ? "#3b82f6"
        : edge.is_inferred
        ? "#a855f7"
        : "#64748b";
      visiblePath.setAttribute("stroke", strokeColor);
      visiblePath.setAttribute(
        "stroke-width",
        isEdgeInPath
          ? "3.2"
          : isEdgeSelected || isConnectedToSelectedNode
          ? "2.6"
          : edge.is_inferred
          ? "1.6"
          : "1.9"
      );
      visiblePath.setAttribute("stroke-opacity", isDimmed ? "0.18" : "0.92");
      if (edge.is_inferred) {
        visiblePath.setAttribute("stroke-dasharray", "5,4");
      }
      visiblePath.setAttribute(
        "marker-end",
        isEdgeInPath
          ? "url(#arrow-path)"
          : isEdgeSelected || isConnectedToSelectedNode
          ? "url(#arrow-active)"
          : edge.is_inferred
          ? "url(#arrow-inferred)"
          : "url(#arrow-explicit)"
      );
      edgeGroup.appendChild(visiblePath);

      if (this.showEdgeLabels || isEdgeSelected || isConnectedToSelectedNode || isEdgeInPath) {
        const edgeText = document.createElementNS(SVG_NS, "text");
        edgeText.setAttribute("x", String(labelX));
        edgeText.setAttribute("y", String(labelY));
        edgeText.setAttribute("text-anchor", "middle");
        edgeText.setAttribute("font-size", isEdgeInPath ? "9.5" : "8.5");
        edgeText.setAttribute("font-weight", isEdgeInPath ? "700" : "500");
        edgeText.setAttribute(
          "fill",
          isEdgeInPath ? "#34d399" : isEdgeSelected || isConnectedToSelectedNode ? "#60a5fa" : "#94a3b8"
        );
        edgeText.textContent = edge.relationship_type;
        edgeGroup.appendChild(edgeText);
      }

      const handleSelectEdge = (evt) => {
        evt.stopPropagation();
        this.selectedEdgeId = edge.edge_id;
        this.selectedNodeId = null;
        this.render(this.nodes, this.edges);
        if (this.onSelectEdge) this.onSelectEdge(edge);
      };

      edgeGroup.addEventListener("click", handleSelectEdge);
      edgeGroup.addEventListener("keydown", (evt) => {
        if (evt.key === "Enter" || evt.key === " ") {
          evt.preventDefault();
          handleSelectEdge(evt);
        }
      });

      viewport.appendChild(edgeGroup);
    });

    // 4. Render Nodes
    nodes.forEach((node) => {
      const p = posMap[node.entity_id];
      const isSelected = this.selectedNodeId === node.entity_id;
      const isNodeInPath = this.highlightedPathNodeIds.has(node.entity_id);
      const isDimmed =
        (isPathActive && !isNodeInPath && !this.selectedNodeId) ||
        (this.selectedNodeId && !neighborIds.has(node.entity_id));

      const g = document.createElementNS(SVG_NS, "g");
      g.setAttribute("class", "cursor-pointer focus:outline-none");
      g.setAttribute("tabindex", "0");
      g.setAttribute("role", "button");
      g.setAttribute("data-node-id", node.entity_id);
      g.setAttribute(
        "aria-label",
        `${node.entity_type} entity ${node.canonical_name}, degree ${node.degree}`
      );
      g.setAttribute("opacity", isDimmed ? "0.22" : "1");

      const radius = radiusMap[node.entity_id] || 10;
      const fillHex = (ENTITY_PALETTE[node.entity_type] || ENTITY_PALETTE.CONCEPT).hex;

      if (isNodeInPath) {
        const pathHalo = document.createElementNS(SVG_NS, "circle");
        pathHalo.setAttribute("cx", String(p.x));
        pathHalo.setAttribute("cy", String(p.y));
        pathHalo.setAttribute("r", String(radius + 6));
        pathHalo.setAttribute("fill", "none");
        pathHalo.setAttribute("stroke", "#10b981");
        pathHalo.setAttribute("stroke-width", "3");
        g.appendChild(pathHalo);
      }

      if (isSelected) {
        const halo = document.createElementNS(SVG_NS, "circle");
        halo.setAttribute("cx", String(p.x));
        halo.setAttribute("cy", String(p.y));
        halo.setAttribute("r", String(radius + 5));
        halo.setAttribute("fill", "none");
        halo.setAttribute("stroke", "#60a5fa");
        halo.setAttribute("stroke-width", "2.5");
        g.appendChild(halo);
      }

      const circle = document.createElementNS(SVG_NS, "circle");
      circle.setAttribute("cx", String(p.x));
      circle.setAttribute("cy", String(p.y));
      circle.setAttribute("r", String(radius));
      circle.setAttribute("fill", fillHex);
      circle.setAttribute("stroke", isSelected || isNodeInPath ? "#ffffff" : "#0f172a");
      circle.setAttribute("stroke-width", isSelected || isNodeInPath ? "2.5" : "2");

      const label = document.createElementNS(SVG_NS, "text");
      label.setAttribute("x", String(p.x));
      label.setAttribute("y", String(p.y + radius + 12));
      label.setAttribute("fill", isNodeInPath ? "#34d399" : isSelected ? "#60a5fa" : "#e2e8f0");
      label.setAttribute("font-size", isSelected || isNodeInPath ? "11" : "10");
      label.setAttribute("font-weight", isSelected || isNodeInPath ? "700" : "500");
      label.setAttribute("text-anchor", "middle");
      label.textContent =
        node.canonical_name.length > 24
          ? node.canonical_name.slice(0, 22) + "…"
          : node.canonical_name;

      g.appendChild(circle);
      g.appendChild(label);

      const hopOrder = this.pathNodeOrder.get(node.entity_id);
      if (hopOrder !== undefined) {
        const hopCircle = document.createElementNS(SVG_NS, "circle");
        hopCircle.setAttribute("cx", String(p.x + radius + 2));
        hopCircle.setAttribute("cy", String(p.y - radius + 1));
        hopCircle.setAttribute("r", "7");
        hopCircle.setAttribute("fill", "#059669");
        hopCircle.setAttribute("stroke", "#ffffff");
        hopCircle.setAttribute("stroke-width", "1.2");
        const hopTxt = document.createElementNS(SVG_NS, "text");
        hopTxt.setAttribute("x", String(p.x + radius + 2));
        hopTxt.setAttribute("y", String(p.y - radius + 4));
        hopTxt.setAttribute("text-anchor", "middle");
        hopTxt.setAttribute("font-size", "8.5");
        hopTxt.setAttribute("font-weight", "700");
        hopTxt.setAttribute("fill", "#ffffff");
        hopTxt.textContent = String(hopOrder);
        g.appendChild(hopCircle);
        g.appendChild(hopTxt);
      }

      const handleSelectNode = (evt) => {
        evt.stopPropagation();
        this.selectedNodeId = node.entity_id;
        this.selectedEdgeId = null;
        this.render(this.nodes, this.edges);
        if (this.onSelectNode) this.onSelectNode(node);
      };

      g.addEventListener("click", handleSelectNode);
      g.addEventListener("keydown", (evt) => {
        if (evt.key === "Enter" || evt.key === " ") {
          evt.preventDefault();
          handleSelectNode(evt);
        }
      });

      viewport.appendChild(g);
    });

    if (focusedNodeId) {
      const escaped = focusedNodeId.replace(/"/g, '\\"');
      this.svg.querySelector(`[data-node-id="${escaped}"]`)?.focus();
    } else if (focusedEdgeId) {
      const escaped = focusedEdgeId.replace(/"/g, '\\"');
      this.svg.querySelector(`[data-edge-id="${escaped}"]`)?.focus();
    }
  }
}
