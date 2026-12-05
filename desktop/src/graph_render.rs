use slint::{Image, Rgba8Pixel, SharedPixelBuffer};

use crate::client::GraphData;

const CANVAS_W: u32 = 880;
const CANVAS_H: u32 = 520;

fn kind_rgb(kind: &str) -> [u8; 3] {
    match kind {
        "fact" => [52, 211, 153],       // Emerald
        "reflection" => [167, 139, 250], // Violet
        "dialogue" => [251, 191, 36],   // Amber
        _ => [56, 189, 248],            // Cyan
    }
}

fn blend_pixel(buf: &mut [u8], w: u32, h: u32, x: i32, y: i32, r: u8, g: u8, b: u8, alpha: f32) {
    if x < 0 || y < 0 || x >= w as i32 || y >= h as i32 || alpha <= 0.0 {
        return;
    }
    let a = alpha.clamp(0.0, 1.0);
    let idx = ((y as u32 * w + x as u32) * 4) as usize;
    let inv = 1.0 - a;
    buf[idx] = (buf[idx] as f32 * inv + r as f32 * a) as u8;
    buf[idx + 1] = (buf[idx + 1] as f32 * inv + g as f32 * a) as u8;
    buf[idx + 2] = (buf[idx + 2] as f32 * inv + b as f32 * a) as u8;
    buf[idx + 3] = 255;
}

fn draw_line(
    buf: &mut [u8],
    w: u32,
    h: u32,
    x0: f32,
    y0: f32,
    x1: f32,
    y1: f32,
    col: [u8; 3],
    alpha: f32,
) {
    let dx = x1 - x0;
    let dy = y1 - y0;
    let steps = dx.abs().max(dy.abs()).ceil().max(1.0) as i32;
    let sx = dx / steps as f32;
    let sy = dy / steps as f32;
    let mut cx = x0;
    let mut cy = y0;
    for _ in 0..=steps {
        blend_pixel(buf, w, h, cx.round() as i32, cy.round() as i32, col[0], col[1], col[2], alpha);
        cx += sx;
        cy += sy;
    }
}

fn draw_glow_circle(
    buf: &mut [u8],
    w: u32,
    h: u32,
    cx: f32,
    cy: f32,
    radius: f32,
    col: [u8; 3],
    alpha: f32,
    selected: bool,
) {
    let glow_r = radius + if selected { 9.0 } else { 5.0 };
    let min_x = (cx - glow_r).floor() as i32;
    let max_x = (cx + glow_r).ceil() as i32;
    let min_y = (cy - glow_r).floor() as i32;
    let max_y = (cy + glow_r).ceil() as i32;

    for y in min_y..=max_y {
        for x in min_x..=max_x {
            let dist = ((x as f32 - cx).powi(2) + (y as f32 - cy).powi(2)).sqrt();
            if dist <= radius {
                let edge_aa = (radius - dist + 0.7).clamp(0.0, 1.0);
                blend_pixel(buf, w, h, x, y, col[0], col[1], col[2], alpha * edge_aa);
            } else if dist <= glow_r {
                let falloff = (1.0 - (dist - radius) / (glow_r - radius)).powi(2);
                blend_pixel(buf, w, h, x, y, col[0], col[1], col[2], alpha * 0.28 * falloff);
            }
            if selected && (dist - (radius + 3.2)).abs() < 1.1 {
                blend_pixel(buf, w, h, x, y, 79, 142, 255, 0.95);
            }
        }
    }
}

pub fn project_nodes(
    graph: &GraphData,
    rot_x: f32,
    rot_y: f32,
    scale: f32,
    width: f32,
    height: f32,
) -> Vec<(f32, f32, f32, f32)> {
    let (sy, cy) = rot_y.sin_cos();
    let (sx, cx) = rot_x.sin_cos();
    let center_x = width * 0.5;
    let center_y = height * 0.5;
    let base_f = width.min(height) * 0.34 * scale;

    graph
        .nodes
        .iter()
        .map(|n| {
            let x1 = n.x * cy + n.z * sy;
            let z1 = -n.x * sy + n.z * cy;
            let y2 = n.y * cx - z1 * sx;
            let z2 = n.y * sx + z1 * cx;
            let denom = (z2 + 4.0).max(0.4);
            let f = base_f / denom;
            (center_x + x1 * f, center_y - y2 * f, z2, 4.0 / denom)
        })
        .collect()
}

pub fn render_graph_image(
    graph: &GraphData,
    filter: &str,
    type_filter: &str,
    rot_x: f32,
    rot_y: f32,
    scale: f32,
    selected: Option<usize>,
) -> Image {
    let mut pixel_buf = SharedPixelBuffer::<Rgba8Pixel>::new(CANVAS_W, CANVAS_H);
    let bytes = pixel_buf.make_mut_bytes();

    // Pure #070809 Antigravity canvas with ultra-subtle radial ambient depth
    for y in 0..CANVAS_H {
        for x in 0..CANVAS_W {
            let dx = (x as f32 / CANVAS_W as f32) - 0.5;
            let dy = (y as f32 / CANVAS_H as f32) - 0.5;
            let d2 = (dx * dx + dy * dy).sqrt();
            let glow = (1.0 - d2 * 1.45).max(0.0);
            let idx = ((y * CANVAS_W + x) * 4) as usize;
            bytes[idx] = (7.0 + glow * 5.0) as u8;
            bytes[idx + 1] = (8.0 + glow * 7.0) as u8;
            bytes[idx + 2] = (9.0 + glow * 11.0) as u8;
            bytes[idx + 3] = 255;
        }
    }

    if graph.nodes.is_empty() {
        return Image::from_rgba8(pixel_buf);
    }

    let needle = filter.trim().to_lowercase();
    let keep: Vec<bool> = graph
        .nodes
        .iter()
        .map(|n| {
            let type_ok = type_filter.is_empty() || n.kind == type_filter;
            let text_ok = needle.is_empty()
                || n.text.to_lowercase().contains(&needle)
                || n.kind.to_lowercase().contains(&needle)
                || n.label.to_lowercase().contains(&needle);
            type_ok && text_ok
        })
        .collect();

    let projected = project_nodes(graph, rot_x, rot_y, scale, CANVAS_W as f32, CANVAS_H as f32);

    for &(a, b, s) in &graph.edges {
        if *keep.get(a).unwrap_or(&false) && *keep.get(b).unwrap_or(&false) {
            if let (Some(&(ax, ay, _, _)), Some(&(bx, by, _, _))) =
                (projected.get(a), projected.get(b))
            {
                let connected = selected == Some(a) || selected == Some(b);
                let alpha = if selected.is_some() && !connected {
                    0.09
                } else if connected {
                    0.82
                } else {
                    s.clamp(0.15, 0.72) * 0.55
                };
                let col = if connected { [79, 142, 255] } else { [94, 134, 189] };
                draw_line(bytes, CANVAS_W, CANVAS_H, ax, ay, bx, by, col, alpha);
            }
        }
    }

    let mut order: Vec<usize> = (0..graph.nodes.len())
        .filter(|&i| *keep.get(i).unwrap_or(&false))
        .collect();
    order.sort_by(|&a, &b| {
        projected[b]
            .2
            .partial_cmp(&projected[a].2)
            .unwrap_or(std::cmp::Ordering::Equal)
    });

    for i in order {
        let n = &graph.nodes[i];
        let (px, py, _, depth_scale) = projected[i];
        let base_r = n.radius.unwrap_or(5.5).clamp(3.5, 11.0);
        let r = (base_r * depth_scale.clamp(0.65, 1.45)).clamp(3.0, 15.0);
        let col = kind_rgb(&n.kind);
        let alpha = depth_scale.clamp(0.45, 1.0);
        draw_glow_circle(bytes, CANVAS_W, CANVAS_H, px, py, r, col, alpha, selected == Some(i));
    }

    Image::from_rgba8(pixel_buf)
}

pub fn hit_test_graph(
    graph: &GraphData,
    filter: &str,
    type_filter: &str,
    rot_x: f32,
    rot_y: f32,
    scale: f32,
    mx: f32,
    my: f32,
    view_w: f32,
    view_h: f32,
) -> Option<usize> {
    if graph.nodes.is_empty() || view_w <= 1.0 || view_h <= 1.0 {
        return None;
    }
    let needle = filter.trim().to_lowercase();
    let projected = project_nodes(graph, rot_x, rot_y, scale, view_w, view_h);
    let mut best: Option<(usize, f32)> = None;
    for (i, n) in graph.nodes.iter().enumerate() {
        let type_ok = type_filter.is_empty() || n.kind == type_filter;
        let text_ok = needle.is_empty()
            || n.text.to_lowercase().contains(&needle)
            || n.kind.to_lowercase().contains(&needle)
            || n.label.to_lowercase().contains(&needle);
        if !type_ok || !text_ok {
            continue;
        }
        let (px, py, _, _) = projected[i];
        let d = ((px - mx).powi(2) + (py - my).powi(2)).sqrt();
        if d < 18.0 && best.map(|(_, bd)| d < bd).unwrap_or(true) {
            best = Some((i, d));
        }
    }
    best.map(|(i, _)| i)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::client::GraphNode;

    #[test]
    fn projects_and_hit_tests_nodes() {
        let graph = GraphData {
            nodes: vec![GraphNode {
                id: "n1".into(),
                label: "fact".into(),
                text: "alpha".into(),
                kind: "fact".into(),
                x: 0.0,
                y: 0.0,
                z: 0.0,
                radius: Some(6.0),
            }],
            edges: Vec::new(),
        };
        let hit = hit_test_graph(&graph, "", "", 0.0, 0.0, 1.0, 440.0, 260.0, 880.0, 520.0);
        assert_eq!(hit, Some(0));
        let img = render_graph_image(&graph, "", "", 0.0, 0.0, 1.0, Some(0));
        assert_eq!(img.size().width, CANVAS_W);
        assert_eq!(img.size().height, CANVAS_H);
    }
}
