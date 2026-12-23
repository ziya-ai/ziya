/**
 * DrawIO Diagram Enhancement Library
 * Fixes rendering issues with maxGraph-generated SVGs, particularly:
 * - ForeignObject positioning when parent has scale transforms
 * - Label positioning for AWS resource icons
 * - Text overflow and clipping issues
 */

/**
 * G-793d89 / D-090 — auto-layout-geometry-label-desync (drawio wave 1, the
 * container/boundary specs w1-08 and w1-09).
 *
 * A drawio container/swimlane/trust-boundary vertex carries its TITLE with the
 * drawio idiom `verticalAlign=top;align=left` (title pinned to the top-left of a
 * wide box). maxGraph emits the label foreignObject spanning the whole box and
 * positions the text horizontally with a CSS `margin-left`; for these wide boxes
 * the emitted margin-left carries the title toward the RIGHT of the box. The old
 * enhancer path only *clamped* that margin-left to stop it overflowing the right
 * edge — which pinned a LEFT-aligned title flush against the right edge (the
 * recorded symptom: "container/boundary titles stranded at the far-right canvas
 * edge, clipped, not on their boxes"). In dark the stranded title lands on the
 * bare canvas and collapses to ~1:1.
 *
 * The correct behaviour is to HONOUR the author's `align`, exactly as
 * `forceTextCellPositioning` already does for text-only cells: place a
 * left-aligned title at the box's left edge + spacingLeft. This predicate
 * identifies the box-title idiom so those vertices are routed through the
 * alignment-honouring path instead of the right-edge clamp.
 *
 * Kept narrow on purpose: only a vertex whose author style asks for a top-left
 * title matches, so ordinary centre/middle leaf boxes are untouched.
 */
export function isBoxTitleLabel(
    style: Record<string, any> | string | null | undefined
): boolean {
    if (!style || typeof style !== 'object') return false;
    const align = String(style['align'] ?? 'center').toLowerCase();
    const vAlign = String(style['verticalAlign'] ?? 'middle').toLowerCase();
    // The drawio container / swimlane / trust-boundary title idiom: text pinned
    // to the top and to the left (or explicitly left with a top-anchored title).
    return align === 'left' && vAlign === 'top';
}

/**
 * G-793d89 / D-090 — pure margin-left solver shared by the text-cell and
 * container-title positioning passes.
 *
 * Given the on-screen rects of a cell's background SHAPE and its label DIV, the
 * accumulated parent-chain scale, the current margin-left and the author's
 * horizontal `align`, return the margin-left (in the pre-scale frame margin-left
 * lives in) that places the label per the author's alignment:
 *   - left:   div left edge at shape left  + spacingLeft
 *   - center: div centre    at shape centre
 *   - right:  div right edge at shape right - spacingRight
 *
 * Byte-identical to the math previously inlined in forceTextCellPositioning;
 * extracted so both passes share one implementation and it can be unit-tested
 * without a live browser (getBoundingClientRect / getBBox return 0 in jsdom).
 */
export function computeAlignedMarginLeft(params: {
    shapeLeft: number;
    shapeWidth: number;
    divLeft: number;
    divWidth: number;
    accumScale: number;
    currentMl: number;
    align?: string;
    spacingLeft?: number;
    spacingRight?: number;
}): number {
    const align = (params.align || 'left').toLowerCase();
    const spacingLeft = params.spacingLeft ?? 0;
    const spacingRight = params.spacingRight ?? 0;
    let accumScale = params.accumScale;
    if (!accumScale || !isFinite(accumScale)) accumScale = 1;

    let screenDx: number;
    if (align === 'center') {
        const shapeCenter = params.shapeLeft + params.shapeWidth / 2;
        const divCenter = params.divLeft + params.divWidth / 2;
        screenDx = shapeCenter - divCenter;
    } else if (align === 'right') {
        const shapeRight = params.shapeLeft + params.shapeWidth;
        const divRight = params.divLeft + params.divWidth;
        screenDx = shapeRight - divRight;
    } else {
        // left (default)
        screenDx = params.shapeLeft - params.divLeft;
    }

    const inset = align === 'left' ? spacingLeft
        : align === 'right' ? -spacingRight
        : 0;
    return params.currentMl + screenDx / accumScale + inset;
}

/**
 * D-385 (gfx-sweep G-436a36) — rotation-style-string-breaks-svg-transform.
 *
 * A cell authored with `rotation=NN` is drawn by maxGraph inside a group whose
 * transform carries a `rotate(θ, cx, cy)`. maxGraph ALREADY positions the label
 * (foreignObject) correctly within that rotated frame using CSS margin-left /
 * padding-top offsets. The foreignObject-positioning passes below, however,
 * (a) convert those CSS offsets to SVG x/y additions and (b) clamp margin-left
 * from the label's axis-aligned getBoundingClientRect. Both assume an
 * UN-rotated frame: the axis-aligned client rect of a rotated div is wider/
 * taller than the true label box, so the clamp over-corrects, and adding the
 * offset to x/y then zeroing the CSS margins displaces the label along the
 * rotated axes — mirroring/dropping it (drawio-w3-06, dark label -> 1.27).
 *
 * The remedy is to LEAVE maxGraph's native placement alone for a rotated cell:
 * detect a real rotation in the label's ancestor transform chain and skip the
 * reposition/clamp for that label. This pure string test is extracted so it can
 * be unit-tested without a browser (transforms are read off ancestor nodes at
 * runtime). A `rotate(0)` / `rotate(360)` (angle that is a multiple of 360) is
 * NOT treated as a rotation — it is a no-op transform and the ordinary
 * positioning must still run, so an unrotated cell is byte-for-byte unchanged.
 */
export function transformChainHasRotation(
    transforms: Array<string | null | undefined>
): boolean {
    if (!Array.isArray(transforms)) return false;
    const rotateRe = /rotate\(\s*(-?[\d.]+)/g;
    for (const t of transforms) {
        if (!t || typeof t !== 'string') continue;
        let m: RegExpExecArray | null;
        rotateRe.lastIndex = 0;
        while ((m = rotateRe.exec(t)) !== null) {
            const angle = parseFloat(m[1]);
            if (Number.isFinite(angle) && angle % 360 !== 0) return true;
        }
    }
    return false;
}

/**
 * DOM wrapper for {@link transformChainHasRotation}: collect the `transform`
 * attributes on `el` and every ancestor up to (not including) the <svg> root
 * and report whether any encodes a real rotation.
 */
export function elementHasRotatedAncestor(el: Element | null): boolean {
    const transforms: Array<string | null> = [];
    let p: Element | null = el;
    while (p && p.tagName !== 'svg' && p.tagName !== 'SVG') {
        transforms.push(p.getAttribute && p.getAttribute('transform'));
        p = p.parentElement;
    }
    return transformChainHasRotation(transforms);
}

export class DrawIOEnhancer {
    /**
     * Fix ALL foreignObject positioning issues
     * MaxGraph uses CSS positioning (margin-left, padding-top) which doesn't work correctly in SVG
     * 
     * @param svgElement The SVG element containing foreignObjects to fix
     * @param graph Optional: The maxGraph instance to update cell geometries (for bounds recalculation)
     */
    static fixAllForeignObjects(svgElement: SVGSVGElement, graph?: any, options?: { explicitLayout?: boolean }): void {
        const isExplicitLayout = options?.explicitLayout ?? graph?.__hasExplicitLayout ?? false;
        console.info('🔧 DrawIOEnhancer: explicitLayout =', isExplicitLayout);

        // For explicit layouts with a graph instance, first force-correct any
        // text-only cells whose foreignObject positioning got confused by
        // maxGraph (common symptom: all text-only cells share the same wrong
        // margin-left). We look up each cell's geometry from the model and
        // compute the absolute SVG coordinates.
        if (isExplicitLayout && graph) {
            DrawIOEnhancer.forceTextCellPositioning(svgElement, graph);
            // G-793d89 / D-090: place container / boundary TITLES at their
            // author top-left alignment before the generic right-edge clamp
            // runs, so a left-aligned title is never stranded at the box's
            // right edge (marks its label data-force-positioned to skip clamp).
            DrawIOEnhancer.positionContainerTitles(svgElement, graph);
        }

        console.info('🔧 DrawIOEnhancer: Fixing ALL foreignObject positioning');

        const cellGeometryUpdates: Array<{ cellId: string, dx: number, dy: number }> = [];

        // Find ALL foreignObjects, not just those in scaled groups
        const allForeignObjects = svgElement.querySelectorAll('foreignObject');
        console.log(`📊 Found ${allForeignObjects.length} total foreignObjects`);

        allForeignObjects.forEach((fo: Element, idx: number) => {
            const foreignObj = fo as SVGForeignObjectElement;
            const innerDiv = foreignObj.querySelector('div') as HTMLDivElement;

            if (!innerDiv) return;

            // Skip foreignObjects already force-positioned by
            // forceTextCellPositioning() above.
            if (foreignObj.getAttribute('data-force-positioned') === 'true') {
                return;
            }

            // D-385: a rotated cell's label is already correctly placed by
            // maxGraph inside the rotate()d group. The reposition/clamp below
            // assume an axis-aligned frame (they read the label's axis-aligned
            // client rect and add CSS offsets to SVG x/y), which mirrors/drops
            // a rotated label. Leave maxGraph's native rotated placement intact.
            if (elementHasRotatedAncestor(foreignObj)) {
                foreignObj.setAttribute('data-enhanced', 'true');
                foreignObj.setAttribute('data-force-positioned', 'true');
                return;
            }

            // Get current SVG attributes
            const currentX = parseFloat(foreignObj.getAttribute('x') || '0');
            const currentY = parseFloat(foreignObj.getAttribute('y') || '0');

            // Get the CSS positioning from inner div FIRST (before checking dimensions)
            // We need this for both fixes
            const style = innerDiv.getAttribute('style') || '';
            const paddingTopMatch = style.match(/padding-top:\s*([\d.]+)px/);
            const marginLeftMatch = style.match(/margin-left:\s*([\d.]+)px/);

            // Try to find the cell ID from parent group
            let cellId: string | null = null;
            let parentElement = foreignObj.parentElement;
            while (parentElement && !cellId) {
                cellId = parentElement.getAttribute('data-cell-id') || parentElement.id;
                parentElement = parentElement.parentElement;
            }

            // CRITICAL FIX: Also fix percentage-based dimensions (width="100%", height="100%")
            // These cause foreignObjects to extend infinitely, breaking bounds calculation
            const currentWidth = foreignObj.getAttribute('width');
            const currentHeight = foreignObj.getAttribute('height');

            if (currentWidth === '100%' || currentHeight === '100%' ||
                (currentWidth && currentWidth.includes('%')) ||
                (currentHeight && currentHeight.includes('%'))) {
                console.log(`  FO ${idx}: Found percentage dimensions - width: ${currentWidth}, height: ${currentHeight}`);

                // For explicit layouts, use the sibling shape element's SVG
                // bounding box as the authoritative size. The content div's
                // computed CSS size is unreliable when width=100% inside a
                // scaled SVG group — it resolves to the full viewport width.
                const parentGroup = foreignObj.parentElement;
                const siblingShape = parentGroup?.querySelector(
                    'rect, ellipse, path[fill]:not([fill="none"]), polygon'
                ) as SVGGraphicsElement | null;

                if (isExplicitLayout && siblingShape) {
                    try {
                        const bbox = siblingShape.getBBox();
                        foreignObj.setAttribute('width', Math.max(bbox.width, 40).toString());
                        foreignObj.setAttribute('height', Math.max(bbox.height, 20).toString());
                        console.log(`  ✅ FO ${idx}: Used sibling shape bounds - width=${bbox.width}px, height=${bbox.height}px`);
                    } catch (e) {
                        foreignObj.setAttribute('width', '100');
                        foreignObj.setAttribute('height', '30');
                    }
                } else {
                    // Auto-layout: use content div's computed size
                    const contentDiv = innerDiv.querySelector('div:last-child') as HTMLElement;

                    if (contentDiv) {
                        const computedStyle = window.getComputedStyle(contentDiv);
                        const contentWidth = contentDiv.offsetWidth || parseFloat(computedStyle.width) || 100;
                        const contentHeight = contentDiv.offsetHeight || parseFloat(computedStyle.height) || 30;

                        foreignObj.setAttribute('width', Math.max(contentWidth, 100).toString());
                        foreignObj.setAttribute('height', Math.max(contentHeight, 30).toString());

                        console.log(`  ✅ FO ${idx}: Fixed dimensions - width=${contentWidth}px, height=${contentHeight}px`);
                    } else {
                        foreignObj.setAttribute('width', '100');
                        foreignObj.setAttribute('height', '30');
                        console.log(`  ⚠️ FO ${idx}: Used fallback dimensions - width=100px, height=30px`);
                    }
                }
            }

            // CRITICAL: ALWAYS apply CSS positioning fix when margin/padding exists
            // Even if we just fixed dimensions above - the two fixes are independent
            const paddingTop = paddingTopMatch ? parseFloat(paddingTopMatch[1]) : 0;
            const marginLeft = marginLeftMatch ? parseFloat(marginLeftMatch[1]) : 0;

            // For explicit-layout diagrams, DON'T convert CSS offsets to SVG positions.
            // MaxGraph uses margin/padding for label alignment within the foreignObject
            // (e.g. centering text). Moving these offsets to SVG x/y displaces the
            // label away from its backing shape. Instead, just ensure overflow is
            // clipped so text stays within its box boundaries.
            if (isExplicitLayout) {
                // Check if there's a sibling shape in the same group.
                // If YES: CSS offsets are for text alignment → skip conversion.
                // If NO: either a text-only vertex (handled by
                // forceTextCellPositioning) or an edge label (positioned
                // by maxGraph along the edge path). Either way, don't
                // touch — the CSS→SVG conversion below is the wrong fix
                // for both cases.
                const parentGroup = foreignObj.parentElement;
                const hasSiblingShape = parentGroup?.querySelector(
                    'rect, ellipse, path[fill]:not([fill="none"]), polygon'
                );
                if (hasSiblingShape) {
                    innerDiv.style.overflow = 'hidden';
                    foreignObj.style.overflow = 'hidden';

                    // Clamp margin-left so labels don't bleed past the cell's
                    // right edge. MaxGraph sometimes places a right-aligned
                    // label with a margin-left that, combined with the text
                    // width, extends past the cell's right boundary (e.g.
                    // the Trust Boundary label sitting on the dashed edge).
                    // Measure the cell width from the sibling shape and cap
                    // margin-left to keep the text inside.
                    try {
                        const siblingShape = hasSiblingShape as SVGGraphicsElement;
                        const bbox = siblingShape.getBBox();
                        const innerStyle = innerDiv.getAttribute('style') || '';
                        const mlMatch = innerStyle.match(/margin-left:\s*(-?[\d.]+)px/);
                        // DIAGNOSTIC: log what we see so we know if this ran
                        if (innerDiv.textContent?.includes('Trust Boundary')) {
                            console.log(`🧪 tb-clamp check:`, {
                                bbox: { w: bbox.width, h: bbox.height },
                                mlMatched: !!mlMatch,
                                mlValue: mlMatch?.[1],
                                divScreenW: innerDiv.getBoundingClientRect().width,
                                innerStyleSnippet: innerStyle.slice(0, 160),
                            });
                        }
                        if (mlMatch) {
                            const currentMl = parseFloat(mlMatch[1]);
                            // Convert the div's screen width back into the
                            // pre-scale frame that margin-left lives in.
                            let accumScale = 1;
                            let p: Element | null = foreignObj.parentElement;
                            while (p && p.tagName !== 'svg' && p.tagName !== 'SVG') {
                                const t = (p.getAttribute && p.getAttribute('transform')) || '';
                                const m = t.match(/scale\(([\d.]+)\)/);
                                if (m) accumScale *= parseFloat(m[1]);
                                p = p.parentElement;
                            }
                            if (!accumScale) accumScale = 1;
                            const preScaleWidth = innerDiv.getBoundingClientRect().width / accumScale;
                            const rightMargin = 16; // pre-scale px from right edge
                            const maxMl = Math.max(0, bbox.width - preScaleWidth - rightMargin);
                            if (currentMl > maxMl) {
                                innerDiv.setAttribute('style',
                                    innerStyle.replace(/margin-left:\s*-?[\d.]+px/, `margin-left: ${maxMl}px`)
                                );
                                console.log(`  📏 Clamped margin-left for FO ${idx}: ${currentMl.toFixed(0)} → ${maxMl.toFixed(0)} (cell w=${bbox.width.toFixed(0)}, text w=${preScaleWidth.toFixed(0)})`);
                            }
                        }
                    } catch { /* getBBox can throw pre-render */ }
                }

                // Fallback for cells whose backing shape isn't a direct
                // sibling (e.g. the trust-boundary outer container where
                // maxGraph renders the dashed rect elsewhere in the SVG
                // hierarchy). Search the broader SVG for any enclosing
                // shape that visually contains the foreignObject, then
                // clamp margin-left so the label fits inside its bounds.
                if (!hasSiblingShape) {
                    try {
                        const divRect = innerDiv.getBoundingClientRect();
                        // Find the dashed/unfilled container whose screen
                        // bbox overlaps the div's bbox the most. Using
                        // point-containment fails here because maxGraph's
                        // oversized label foreignObjects often extend past
                        // their actual cell's visible bounds.
                        const candidates = Array.from(
                            svgElement.querySelectorAll('rect, path')
                        ).filter(el => {
                            // An edge line is also an unfilled path. maxGraph marks
                            // it pointer-events="stroke"; a vertex shape is "all".
                            if (el.getAttribute('pointer-events') === 'stroke') return false;
                            const fill = el.getAttribute('fill');
                            const dash = el.getAttribute('stroke-dasharray');
                            return fill === 'none' || !!dash;
                        });
                        const bestRef: { current: { el: SVGGraphicsElement; r: DOMRect; overlap: number; dashed: boolean } | null } = { current: null };
                        candidates.forEach(c => {
                            const r = c.getBoundingClientRect();
                            // Skip tiny shapes (edge markers, icon internals)
                            if (r.width < 100 || r.height < 100) return;
                            const ox = Math.max(0, Math.min(divRect.x + divRect.width, r.x + r.width) - Math.max(divRect.x, r.x));
                            const oy = Math.max(0, Math.min(divRect.y + divRect.height, r.y + r.height) - Math.max(divRect.y, r.y));
                            const overlap = ox * oy;
                            if (overlap <= 0) return;
                            const dashed = !!c.getAttribute('stroke-dasharray');
                            // Prefer dashed over filled-none; then larger overlap
                            const best = bestRef.current;
                            if (!best ||
                                (dashed && !best.dashed) ||
                                (dashed === best.dashed && overlap > best.overlap)) {
                                bestRef.current = { el: c as SVGGraphicsElement, r, overlap, dashed };
                            }
                        });
                        const enclosing = bestRef.current?.el || null;
                        if (enclosing) {
                            const encRect = enclosing.getBoundingClientRect();
                            const overshoot = (divRect.x + divRect.width) - (encRect.x + encRect.width);
                            if (overshoot > 16) {
                                // Convert overshoot screen-px back to pre-scale frame
                                let accumScale = 1;
                                let p: Element | null = foreignObj.parentElement;
                                while (p && p.tagName !== 'svg' && p.tagName !== 'SVG') {
                                    const t = (p.getAttribute && p.getAttribute('transform')) || '';
                                    const m = t.match(/scale\(([\d.]+)\)/);
                                    if (m) accumScale *= parseFloat(m[1]);
                                    p = p.parentElement;
                                }
                                if (!accumScale) accumScale = 1;
                                const reduction = (overshoot + 16) / accumScale;
                                const innerStyle = innerDiv.getAttribute('style') || '';
                                const mlMatch = innerStyle.match(/margin-left:\s*(-?[\d.]+)px/);
                                if (mlMatch) {
                                    const currentMl = parseFloat(mlMatch[1]);
                                    const newMl = Math.max(0, currentMl - reduction);
                                    innerDiv.setAttribute('style',
                                        innerStyle.replace(/margin-left:\s*-?[\d.]+px/, `margin-left: ${newMl}px`)
                                    );
                                    console.log(`  📏 Fallback-clamped margin-left for FO ${idx}: ${currentMl.toFixed(0)} → ${newMl.toFixed(0)} (overshoot=${overshoot.toFixed(0)}px)`);
                                }
                            }
                        }
                    } catch { /* getBBox/getBoundingClientRect can throw */ }
                }

                foreignObj.setAttribute('data-enhanced', 'true');
                console.log(`  FO ${idx}: Explicit layout — skipping CSS→SVG conversion (handled elsewhere)`);
                return;
            }

            if (marginLeft !== 0 || paddingTop !== 0) {
                // We found CSS positioning - this is the bug!
                // Get CURRENT x/y (which might be null/0)
                const currentSvgX = parseFloat(foreignObj.getAttribute('x') || '0');
                const currentSvgY = parseFloat(foreignObj.getAttribute('y') || '0');

                console.log(`  FO ${idx}: Found CSS positioning - margin-left: ${marginLeft}px, padding-top: ${paddingTop}px`);
                console.log(`  FO ${idx}: Current SVG position - x: ${currentSvgX}, y: ${currentSvgY}`);

                // Move CSS offsets to SVG coordinates
                foreignObj.setAttribute('x', (currentSvgX + marginLeft).toString());
                foreignObj.setAttribute('y', (currentSvgY + paddingTop).toString());

                // Remove CSS positioning from inner div
                innerDiv.style.paddingTop = '0';
                innerDiv.style.marginLeft = '0';

                // Track geometry updates for maxGraph model
                if (cellId && (marginLeft !== 0 || paddingTop !== 0)) {
                    cellGeometryUpdates.push({
                        cellId,
                        dx: marginLeft,
                        dy: paddingTop
                    });
                }

                console.log(`  ✅ FO ${idx}: Fixed positioning - new x=${currentSvgX + marginLeft}, y=${currentSvgY + paddingTop}`);

            }

            // Mark as enhanced (after all fixes)
            foreignObj.setAttribute('data-enhanced', 'true');
        });

        // If we have a graph instance, update cell geometries in the model
        if (graph && cellGeometryUpdates.length > 0) {
            console.info('🔧 DrawIOEnhancer: Updating cell geometries in maxGraph model');
            const model = graph.getModel();

            model.beginUpdate();
            try {
                cellGeometryUpdates.forEach(update => {
                    const cell = model.getCell(update.cellId);
                    if (cell) {
                        const geometry = cell.getGeometry();
                        if (geometry) {
                            // Clone geometry to trigger change detection
                            const newGeometry = geometry.clone();

                            // Note: For labels, we don't change the cell position,
                            // we're just ensuring the rendering is correct
                            // The CSS positioning was wrong, not the geometry
                            // So we actually DON'T need to update geometry here

                            console.log(`  Cell ${update.cellId}: Geometry already correct, CSS positioning was the issue`);
                        }
                    }
                });
            } finally {
                model.endUpdate();
            }
        }

        console.log(`✅ Fixed ${allForeignObjects.length} foreignObjects`);
    }

    /**
     * This method walks the maxGraph model, finds text-only cells, matches
     * them to their rendered foreignObjects via normalized label text, and
     * rewrites the foreignObject to use absolute SVG x/y/w/h from the cell's
     * geometry. The wrong CSS margin-left and padding-top are neutralized.
     */
    static forceTextCellPositioning(svgElement: SVGSVGElement, graph: any): void {
        const model = graph.getModel?.() || graph.model;
        if (!model) return;

        // Collect text-only cells from the model. We resolve each cell's
        // actual ON-SCREEN position from the view state (which includes
        // translate + scale), not from raw XML geometry — because maxGraph's
        // other rendering (e.g. sibling background rects) uses view state
        // coordinates, and we need our foreignObject to match those.
        const textCells: Array<{ id: string; cell: any; value: string; x: number; y: number; w: number; h: number }> = [];
        const visit = (cell: any, offsetX: number, offsetY: number) => {
            if (!cell) return;
            const geom = cell.getGeometry?.();
            const style = cell.getStyle?.();
            // maxGraph parses `text;...` style strings as {text: 1} since the
            // leading "text" has no '=' and isn't in the shape name list.
            const isText = style && typeof style === 'object' &&
                (style['shape'] === 'text' || style['text'] === 1 || style['text'] === '1');
            const absX = geom ? offsetX + (geom.x || 0) : offsetX;
            const absY = geom ? offsetY + (geom.y || 0) : offsetY;

            if (cell.isVertex?.() && isText && geom && cell.getValue()) {
                // Use raw absolute cell geometry (pre-scale). This matches
                // the coordinate frame that maxGraph's CSS margin-left uses
                // inside the scale(N) parent group. Using view-state coords
                // here would give us screen-space values that render in the
                // wrong position after the parent's scale transform applies.
                textCells.push({
                    id: cell.getId(),
                    cell,
                    value: String(cell.getValue()).trim(),
                    x: absX, y: absY, w: geom.width, h: geom.height,
                });
            }

            const childCount = cell.getChildCount?.() || (cell.children?.length ?? 0);
            for (let i = 0; i < childCount; i++) {
                const child = cell.getChildAt?.(i) ?? cell.children?.[i];
                // Children of root cells (0 and 1) render at their own geometry.
                // Children of non-root cells (e.g. swimlanes) render relative
                // to the parent's absolute position.
                const cellId = cell.getId?.();
                const parentIsRoot = cellId === '0' || cellId === '1';
                visit(child, parentIsRoot ? 0 : absX, parentIsRoot ? 0 : absY);
            }
        };
        visit(model.getRoot?.(), 0, 0);

        if (textCells.length === 0) {
            console.log('🎯 forceTextCellPositioning: No text-only cells found');
            return;
        }
        console.log(`🎯 forceTextCellPositioning: Found ${textCells.length} text cells to verify`);

        // Use maxGraph's own view state to locate each cell's rendered DOM
        // nodes — this is the authoritative cell→DOM pairing, no text
        // matching or coordinate assumptions needed. For each text cell:
        //   state.shape.node — SVG group containing the background rect
        //   state.text.node  — SVG group containing the label foreignObject
        // We then read both elements' actual rendered screen positions and
        // shift the label's margin-left so the text aligns with its shape.
        const view = graph.view;

        textCells.forEach(tc => {
            const cell = typeof model.getCell === 'function'
                ? model.getCell(tc.id)
                : null;
            const state = cell && view?.getState ? view.getState(cell) : null;
            if (!state) {
                console.log(`  ⚠️ No view state for text cell ${tc.id}`);
                return;
            }

            const shapeNode: Element | null = state.shape?.node || null;
            const labelNode: Element | null = state.text?.node || null;
            if (!shapeNode || !labelNode) {
                console.log(`  ⚠️ Missing shape or label node for ${tc.id}`);
                return;
            }

            const foreignObj = labelNode.querySelector('foreignObject') as SVGForeignObjectElement | null;
            if (!foreignObj) {
                console.log(`  ⚠️ No foreignObject under label node for ${tc.id}`);
                return;
            }
            const innerDiv = foreignObj.querySelector('div') as HTMLDivElement | null;
            if (!innerDiv) return;

            // D-385: maxGraph already places a ROTATED cell's label correctly
            // inside the rotate()d group. The shape/label screen measurement
            // below uses getBoundingClientRect (axis-aligned), so for a rotated
            // cell it computes a bogus margin-left and mirrors/drops the label.
            // This pass runs BEFORE the rotation guard in fixAllForeignObjects
            // and marks labels data-force-positioned, which would let the damage
            // slip past that guard — so skip rotated cells here too. We return
            // WITHOUT marking data-force-positioned, letting the main loop's
            // rotation guard tag it and keep maxGraph's native placement.
            // D-385: maxGraph already places a ROTATED cell's label correctly
            // inside the rotate()d group. The shape/label screen measurement
            // below uses getBoundingClientRect (axis-aligned), so for a rotated
            // cell it computes a bogus margin-left and mirrors/drops the label.
            // This pass runs BEFORE the rotation guard in fixAllForeignObjects
            // and marks labels data-force-positioned, which would let the damage
            // slip past that guard — so skip rotated cells here too. We return
            // WITHOUT marking data-force-positioned, letting the main loop's
            // rotation guard tag it and keep maxGraph's native placement.
            if (elementHasRotatedAncestor(foreignObj)) {
                console.log(`  ↻ forceTextCellPositioning: skipping rotated cell ${tc.id} — native placement kept`);
                return;
            }

            // DIAGNOSTIC: log what state.shape.node actually IS for this cell.
            // For text-style cells, it may be an invisible/empty element rather
            // than the visible background rect we want to align with.
            if (tc.id === 'dp_note' || tc.id === 'merlin_note' || tc.id === 'mirror_note') {
                const shapeInner = shapeNode.querySelector('rect, ellipse, path, polygon');
                console.log(`🔬 DIAG ${tc.id}:`, {
                    shapeTag: shapeNode.tagName,
                    shapeInnerTag: shapeInner?.tagName,
                    shapeHasFill: shapeInner?.getAttribute('fill'),
                    shapeRect: shapeNode.getBoundingClientRect(),
                    labelTag: labelNode.tagName,
                    labelRect: labelNode.getBoundingClientRect(),
                    foRect: foreignObj.getBoundingClientRect(),
                    divRect: innerDiv.getBoundingClientRect(),
                    // What visible gray rects exist in the SVG
                    grayRects: Array.from((foreignObj.ownerSVGElement?.querySelectorAll('rect[fill="#f5f5f5"]') || []))
                        .map(r => ({ attrs: { x: r.getAttribute('x'), y: r.getAttribute('y'), w: r.getAttribute('width'), h: r.getAttribute('height') }, screen: r.getBoundingClientRect() })),
                });
            }

            // Measure actual on-screen positions of the shape (background)
            // and the label's inner div (where the text renders).
            const shapeScreen = shapeNode.getBoundingClientRect();
            const divScreen = innerDiv.getBoundingClientRect();

            // Read the cell's declared text inset. When authors set
            // spacingLeft in the style (e.g. spacingLeft=4), they want
            // the text to sit that many pixels inside the box's left
            // edge. maxGraph normally honors this for non-text shapes;
            // for text-style cells we need to apply it ourselves.
            const cellStyle = tc.cell.getStyle?.();
            const spacingLeft = cellStyle && typeof cellStyle === 'object'
                ? (parseFloat(cellStyle['spacingLeft']) || 0)
                : 0;
            const spacingRight = cellStyle && typeof cellStyle === 'object'
                ? (parseFloat(cellStyle['spacingRight']) || 0)
                : 0;
            // Honor the cell's declared horizontal alignment.
            const align = cellStyle && typeof cellStyle === 'object'
                ? (cellStyle['align'] || 'left')
                : 'left';

            // Convert screen-px delta to the margin-left coordinate frame,
            // which is scaled by the accumulated parent-chain scale.
            let accumScale = 1;
            let p: Element | null = foreignObj.parentElement;
            while (p && p.tagName !== 'svg' && p.tagName !== 'SVG') {
                const t = (p.getAttribute && p.getAttribute('transform')) || '';
                const m = t.match(/scale\(([\d.]+)\)/);
                if (m) accumScale *= parseFloat(m[1]);
                p = p.parentElement;
            }
            if (!accumScale || !isFinite(accumScale)) accumScale = 1;

            const styleStr = innerDiv.getAttribute('style') || '';
            const mlMatch = styleStr.match(/margin-left:\s*(-?[\d.]+)px/);
            const currentMl = mlMatch ? parseFloat(mlMatch[1]) : 0;
            // Honour the author's alignment via the shared solver (also used by
            // positionContainerTitles for container/boundary titles — G-793d89).
            const newMl = computeAlignedMarginLeft({
                shapeLeft: shapeScreen.x, shapeWidth: shapeScreen.width,
                divLeft: divScreen.x, divWidth: divScreen.width,
                accumScale, currentMl, align,
                spacingLeft, spacingRight,
            });
            const screenDx = (newMl - currentMl - (align === 'left' ? spacingLeft : align === 'right' ? -spacingRight : 0)) * accumScale;

            const newStyle = mlMatch
                ? styleStr.replace(/margin-left:\s*-?[\d.]+px/, `margin-left: ${newMl}px`)
                : styleStr + `; margin-left: ${newMl}px;`;
            innerDiv.setAttribute('style', newStyle);
            // Do NOT set overflow:hidden — it interacts badly with
            // maxGraph's vertical-centering hack (height:1px + padding-top).

            foreignObj.setAttribute('data-force-positioned', 'true');
            console.log(
                `  ✅ Aligned ${tc.id}: screenDx=${screenDx.toFixed(1)}px, `+
                `margin-left ${currentMl.toFixed(1)} → ${newMl.toFixed(1)} `+
                `(scale=${accumScale.toFixed(3)})`
            );
        });
    }

    /**
     * G-793d89 / D-090 — position container / swimlane / trust-boundary TITLES
     * at their author-declared alignment (top-left), instead of letting the
     * generic overflow clamp strand a left-aligned title at the box's right
     * edge.
     *
     * Walks the model for box vertices whose author style is the title idiom
     * (`verticalAlign=top;align=left`, see isBoxTitleLabel) and rewrites their
     * label foreignObject's margin-left so the title sits at the box's left edge
     * + spacingLeft — reusing the same shape-vs-div screen measurement and the
     * shared computeAlignedMarginLeft solver that forceTextCellPositioning uses
     * for text-only cells. Each fixed label is marked data-force-positioned so
     * the generic clamp in fixAllForeignObjects skips it.
     *
     * Structural / theme-independent: keeps the title on its box in BOTH themes,
     * which is what stops the dark-canvas ~1:1 collapse of a stranded title.
     */
    static positionContainerTitles(svgElement: SVGSVGElement, graph: any): void {
        const model = graph?.getModel?.() || graph?.model;
        const view = graph?.view;
        if (!model || !view?.getState) return;

        const titles: Array<{ id: string; cell: any }> = [];
        const visit = (cell: any) => {
            if (!cell) return;
            if (cell.isVertex?.() && cell.getValue?.()) {
                const style = cell.getStyle?.();
                const valueStr = String(cell.getValue()).trim();
                if (valueStr.length > 0 && isBoxTitleLabel(style)) {
                    // Exclude genuine text-only cells — those are already handled
                    // by forceTextCellPositioning and marked data-force-positioned.
                    const isText = style && typeof style === 'object' &&
                        (style['shape'] === 'text' || style['text'] === 1 || style['text'] === '1');
                    if (!isText) titles.push({ id: cell.getId(), cell });
                }
            }
            const childCount = cell.getChildCount?.() || (cell.children?.length ?? 0);
            for (let i = 0; i < childCount; i++) {
                visit(cell.getChildAt?.(i) ?? cell.children?.[i]);
            }
        };
        visit(model.getRoot?.());

        if (titles.length === 0) return;
        console.log(`🏷️ positionContainerTitles: ${titles.length} box title(s) to align`);

        titles.forEach(({ id, cell }) => {
            const state = view.getState(cell);
            const shapeNode: Element | null = state?.shape?.node || null;
            const labelNode: Element | null = state?.text?.node || null;
            if (!shapeNode || !labelNode) return;

            const foreignObj = labelNode.querySelector('foreignObject') as SVGForeignObjectElement | null;
            if (!foreignObj) return;
            const innerDiv = foreignObj.querySelector('div') as HTMLDivElement | null;
            if (!innerDiv) return;

            // D-385: a rotated title is placed correctly by maxGraph; the
            // axis-aligned screen measurement below would misplace it, and
            // marking it data-force-positioned would hide that from the
            // fixAllForeignObjects rotation guard. Skip rotated cells here.
            if (elementHasRotatedAncestor(foreignObj)) return;

            const shapeScreen = shapeNode.getBoundingClientRect();
            const divScreen = innerDiv.getBoundingClientRect();

            const cellStyle = cell.getStyle?.();
            const spacingLeft = cellStyle && typeof cellStyle === 'object'
                ? (parseFloat(cellStyle['spacingLeft']) || 0) : 0;

            let accumScale = 1;
            let p: Element | null = foreignObj.parentElement;
            while (p && p.tagName !== 'svg' && p.tagName !== 'SVG') {
                const t = (p.getAttribute && p.getAttribute('transform')) || '';
                const m = t.match(/scale\(([\d.]+)\)/);
                if (m) accumScale *= parseFloat(m[1]);
                p = p.parentElement;
            }
            if (!accumScale || !isFinite(accumScale)) accumScale = 1;

            const styleStr = innerDiv.getAttribute('style') || '';
            const mlMatch = styleStr.match(/margin-left:\s*(-?[\d.]+)px/);
            const currentMl = mlMatch ? parseFloat(mlMatch[1]) : 0;

            const newMl = computeAlignedMarginLeft({
                shapeLeft: shapeScreen.x, shapeWidth: shapeScreen.width,
                divLeft: divScreen.x, divWidth: divScreen.width,
                accumScale, currentMl, align: 'left', spacingLeft,
            });

            const newStyle = mlMatch
                ? styleStr.replace(/margin-left:\s*-?[\d.]+px/, `margin-left: ${newMl}px`)
                : styleStr + `; margin-left: ${newMl}px;`;
            innerDiv.setAttribute('style', newStyle);
            // Prevent the generic right-edge clamp in fixAllForeignObjects from
            // running on this label and undoing the left alignment.
            foreignObj.setAttribute('data-force-positioned', 'true');
            console.log(`  🏷️ Title ${id}: margin-left ${currentMl.toFixed(1)} → ${newMl.toFixed(1)} (left-aligned)`);
        });
    }

    /**
     * D-091: the pure size-decision for a rendered arrowhead marker.
     *
     * maxGraph draws a marker at `(endSize + strokeWidth)` model units. The drawio plugin
     * pins `endSize = 3` on every edge on the assumption that fit() magnifies the view
     * (~2x), landing the marker in a legible ~6-9px band. But a WIDE diagram (many nodes
     * across, e.g. drawio-w2-11 / drawio-w2-15) is fit-scaled DOWN, so `3 * scale(<1)`
     * collapses the arrowhead to sub-pixel — the "arrowheads dropped" regression. The
     * previous normaliser only ever shrank OVER-sized markers, so a collapsed marker was
     * left dropped.
     *
     * Returns the scale to apply about the marker centre:
     *   - `> maxMarkerPx`  -> shrink (unchanged legacy behaviour),
     *   - `< minMarkerPx`  -> GROW back to the floor (the fix; > 1),
     *   - otherwise        -> exactly 1 (no-op): every marker already in the legible band
     *     — i.e. the entire currently-correct corpus — is left untouched, so this cannot
     *     regress a spec that already renders. A non-finite / zero measurement (getBBox on
     *     an unlaid-out node) also yields 1. Geometry only, so theme-independent.
     */
    static computeMarkerNormalizationScale(
        maxDim: number,
        minMarkerPx: number,
        maxMarkerPx: number
    ): number {
        if (!Number.isFinite(maxDim) || maxDim <= 0) return 1;
        if (maxDim > maxMarkerPx) return maxMarkerPx / maxDim;
        if (maxDim < minMarkerPx) return minMarkerPx / maxDim;
        return 1;
    }

    /**
     * True when `path`'s bounding box contains the bounding box of every
     * unfilled line/path in `parent`.  That is the signature of a vertex shape
     * body drawn with foreground detail in the same group (the cylinder3 front
     * arc, the note fold), not of an arrowhead, which sits at the end of its
     * edge line and never encloses it.  A sibling that cannot be measured
     * counts as not enclosed, so unmeasurable groups keep marker treatment.
     */
    static enclosesUnfilledSiblings(path: SVGGraphicsElement, parent: Element, eps: number = 0.5): boolean {
        let outer: { x: number; y: number; width: number; height: number };
        try {
            outer = path.getBBox();
        } catch {
            return false;
        }
        const others = Array.from(parent.querySelectorAll('path[fill="none"], polyline, line'));
        if (others.length === 0) return false;
        for (const el of others) {
            const getBBox = (el as SVGGraphicsElement).getBBox;
            if (typeof getBBox !== 'function') return false;
            let b: { x: number; y: number; width: number; height: number };
            try {
                b = getBBox.call(el);
            } catch {
                return false;
            }
            if (!b || b.x < outer.x - eps || b.y < outer.y - eps ||
                b.x + b.width > outer.x + outer.width + eps ||
                b.y + b.height > outer.y + outer.height + eps) {
                return false;
            }
        }
        return true;
    }

    /*
     * MaxGraph draws markers as inline SVG paths whose size is
     * (endSize + strokeWidth). After fit() scales the view, markers
     * can appear disproportionately large OR (on a fit-downscaled wide
     * diagram) collapse to sub-pixel. This post-processes the SVG to
     * keep marker paths inside a legible [minMarkerPx, maxMarkerPx] band:
     * oversized markers are shrunk and collapsed ones are grown back
     * (D-091). Markers already in-band are left byte-for-byte unchanged.
     *
     * Markers are identified as small filled path elements that are
     * children of edge shape groups (groups containing a polyline or
     * path with no fill).
     */
    static scaleDownArrowMarkers(
        svgElement: SVGSVGElement,
        maxMarkerPx: number = 12,
        minMarkerPx: number = 4,
        viewScale: number = 1
    ): void {
        // Find groups that contain edge shapes (polyline or unfilled path + filled path siblings)
        const allPaths = svgElement.querySelectorAll('path[fill]:not([fill="none"])');
        let scaled = 0;

        // D-091: getBBox() reports the marker's INTRINSIC local size, which is
        // unaffected by the ancestor view-scale transform that fitCenter applies.
        // The on-screen size is `localDim * viewScale`, so the legibility band must
        // be decided against the screen size, not the local size. A wide diagram is
        // fit-DOWNscaled (viewScale < 1), collapsing a local ~4px marker to sub-pixel;
        // a narrow one is fit-UPscaled (viewScale > 1). We therefore normalise in
        // SCREEN space and apply the correction in LOCAL space (the path lives inside
        // the scaled view group, so a local factor f renders as `screenDim * f`).
        const effViewScale = Number.isFinite(viewScale) && viewScale > 0 ? viewScale : 1;

        allPaths.forEach((pathEl: Element) => {
            const path = pathEl as SVGPathElement;
            // Marker paths are small, filled, and siblings of an unfilled line/path
            const parent = path.parentElement;
            if (!parent) return;

            // Check if this group contains a line element (edge body)
            const hasEdgeLine = parent.querySelector(
                'path[fill="none"], polyline, line'
            );
            if (!hasEdgeLine) return;

            // A vertex shape body (cylinder3, note) shares its group with
            // unfilled foreground strokes and so looks like an edge group.
            // Shrinking it to marker size made the body vanish and left only
            // the arc/fold.  It encloses those strokes; a marker never does.
            if (DrawIOEnhancer.enclosesUnfilledSiblings(path, parent)) return;

            // Measure the path's bounding box
            try {
                const bbox = path.getBBox();
                const maxDim = Math.max(bbox.width, bbox.height);
                // Effective on-screen size after fitCenter's view-scale transform.
                const screenDim = maxDim * effViewScale;

                // Decide the band on the SCREEN size; the returned factor applied
                // in local space lands the on-screen size back inside the band.
                const scaleFactor = DrawIOEnhancer.computeMarkerNormalizationScale(
                    screenDim, minMarkerPx, maxMarkerPx
                );
                if (scaleFactor !== 1) {
                    // Scale around the path's center point
                    const cx = bbox.x + bbox.width / 2;
                    const cy = bbox.y + bbox.height / 2;
                    const existing = path.getAttribute('transform') || '';
                    path.setAttribute('transform',
                        `${existing} translate(${cx},${cy}) scale(${scaleFactor.toFixed(3)}) translate(${-cx},${-cy})`
                    );
                    scaled++;
                }
            } catch (e) {
                // getBBox can throw if element isn't rendered yet
            }
        });

        if (scaled > 0) {
            console.info(`🔧 DrawIOEnhancer: Normalised ${scaled} arrow markers to [${minMarkerPx}, ${maxMarkerPx}]px`);
        }
    }

    /**
     * Fix foreignObject positioning issues caused by scaled parent groups
     * maxGraph uses CSS positioning inside SVG which breaks with transforms
     * @deprecated Use fixAllForeignObjects instead
     */
    static fixForeignObjectPositioning(svgElement: SVGSVGElement): void {
        console.info('🔧 DrawIOEnhancer: Fixing foreignObject positioning in scaled groups');

        // Find all g elements with scale transforms
        const scaledGroups = svgElement.querySelectorAll('g[transform*="scale"]');
        console.log(`📊 Found ${scaledGroups.length} scaled groups`);

        scaledGroups.forEach((group: Element) => {
            const transform = (group as SVGGElement).getAttribute('transform');
            if (!transform) return;

            // Extract scale value
            const scaleMatch = transform.match(/scale\(([\d.]+)\)/);
            if (!scaleMatch) return;

            const scale = parseFloat(scaleMatch[1]);
            console.log(`🔄 Processing scaled group with scale=${scale.toFixed(4)}`);

            // Find all foreignObjects in this scaled group
            const foreignObjects = (group as SVGGElement).querySelectorAll('foreignObject');
            console.log(`  Found ${foreignObjects.length} foreignObjects`);

            foreignObjects.forEach((fo: Element, foIdx: number) => {
                const foreignObj = fo as SVGForeignObjectElement;
                const innerDiv = foreignObj.querySelector('div') as HTMLDivElement;

                if (!innerDiv) return;

                // Get the positioning from the inner div's style
                const style = innerDiv.getAttribute('style') || '';
                const paddingTopMatch = style.match(/padding-top:\s*([\d.]+)px/);
                const marginLeftMatch = style.match(/margin-left:\s*([\d.]+)px/);

                if (!paddingTopMatch || !marginLeftMatch) return;

                const paddingTop = parseFloat(paddingTopMatch[1]);
                const marginLeft = parseFloat(marginLeftMatch[1]);

                // Convert CSS positioning to SVG coordinates accounting for scale
                const svgX = marginLeft / scale;
                const svgY = paddingTop / scale;

                // Get the width/height from the foreignObject or inner content
                let width = parseFloat(foreignObj.getAttribute('width') || '0');
                let height = parseFloat(foreignObj.getAttribute('height') || '0');

                // If dimensions are percentages (e.g., "544%"), we need to calculate actual dimensions
                const widthAttr = foreignObj.getAttribute('width') || '';
                const heightAttr = foreignObj.getAttribute('height') || '';

                if (widthAttr.includes('%')) {
                    // For percentages, use the SVG viewBox or actual content size
                    const content = innerDiv.querySelector('div:last-child') as HTMLElement;
                    if (content) {
                        width = content.offsetWidth / scale;
                    } else {
                        width = 100; // fallback
                    }
                }

                if (heightAttr.includes('%')) {
                    const content = innerDiv.querySelector('div:last-child') as HTMLElement;
                    if (content) {
                        height = content.offsetHeight / scale;
                    } else {
                        height = 30; // fallback
                    }
                }

                // Set absolute SVG coordinates
                foreignObj.setAttribute('x', svgX.toFixed(2));
                foreignObj.setAttribute('y', svgY.toFixed(2));
                foreignObj.setAttribute('width', width.toFixed(2));
                foreignObj.setAttribute('height', height.toFixed(2));

                // Remove percentage-based dimensions
                if (foreignObj.getAttribute('width')?.includes('%')) {
                    foreignObj.removeAttribute('width');
                }
                if (foreignObj.getAttribute('height')?.includes('%')) {
                    foreignObj.removeAttribute('height');
                }

                // Simplify inner div to just flex positioning (SVG will handle x/y)
                innerDiv.setAttribute('style', 'display: flex; align-items: center; justify-content: center;');

                console.log(`  ✅ FO ${foIdx}: Fixed positioning x=${svgX.toFixed(1)}, y=${svgY.toFixed(1)}, w=${width.toFixed(1)}, h=${height.toFixed(1)}`);
            });
        });
    }

    /**
     * Fix label positioning for AWS resource icons
     * Ensures labels appear below icons instead of far to the right
     */
    static fixAWSIconLabeling(svgElement: SVGSVGElement): void {
        console.info('🔧 DrawIOEnhancer: Fixing AWS icon label positioning');

        const foreignObjects = svgElement.querySelectorAll('foreignObject');
        let fixedCount = 0;

        foreignObjects.forEach((fo: Element) => {
            const innerDiv = fo.querySelector('div') as HTMLDivElement;
            if (!innerDiv) return;

            // Add flex centering for better label positioning
            const currentStyle = innerDiv.getAttribute('style') || '';
            if (!currentStyle.includes('display: flex')) {
                innerDiv.setAttribute('style', 'display: flex; flex-direction: column; align-items: center; justify-content: center;');
                fixedCount++;
            }
        });

        console.log(`✅ Fixed ${fixedCount} AWS icon labels`);
    }
}
