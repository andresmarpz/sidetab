//! The pairing QR code: encoded once into an RGBA texture and drawn as one nearest-neighbour
//! image, so a rebuild costs no encoding and no per-module geometry.

use qrcodegen::{QrCode, QrCodeEcc};
use rune::{Color, El, ImageFilter, Pixels, el};

pub const QUIET_ZONE_MODULES: u32 = 4;

#[derive(Clone, Debug)]
pub struct QrImage {
    pixels: Pixels,
    modules: u32,
}

impl QrImage {
    /// Encodes `uri` at error correction level M into a one-texel-per-module RGBA8 image with a
    /// four-module white quiet zone on every side.
    pub fn encode(uri: &str) -> Result<Self, String> {
        let code = QrCode::encode_text(uri, QrCodeEcc::Medium)
            .map_err(|error| format!("could not encode QR: {error}"))?;
        let modules = code.size() as u32;
        let side = modules + 2 * QUIET_ZONE_MODULES;
        let mut rgba = vec![255u8; (side * side * 4) as usize];
        for y in 0..modules {
            for x in 0..modules {
                if !code.get_module(x as i32, y as i32) {
                    continue;
                }
                let at = ((y + QUIET_ZONE_MODULES) * side + x + QUIET_ZONE_MODULES) * 4;
                rgba[at as usize..at as usize + 4].copy_from_slice(&[0, 0, 0, 255]);
            }
        }
        Ok(QrImage { pixels: Pixels::from_rgba(side, side, rgba), modules })
    }

    pub fn pixels(&self) -> &Pixels {
        &self.pixels
    }

    /// The QR matrix side, without the quiet zone.
    #[allow(dead_code)]
    pub fn modules(&self) -> u32 {
        self.modules
    }

    /// The backing texture side, quiet zone included.
    #[allow(dead_code)]
    pub fn texel_side(&self) -> u32 {
        self.modules + 2 * QUIET_ZONE_MODULES
    }
}

/// The pairing code as a crisp image. The white quiet zone is baked in, so it sits on any surface.
pub fn qr_code(image: &QrImage, size_pt: f32) -> El {
    el()
        .key("pair-qr-code")
        .size(size_pt, size_pt)
        .radius(10.0)
        .fill(Color::WHITE)
        .pixels(image.pixels())
        .image_filter(ImageFilter::Nearest)
        .role("img")
        .label("Pairing QR code")
}

#[cfg(test)]
mod tests {
    use super::*;
    use rune::{App, AppSpec, Env};

    const URI: &str = "sidetab://pair?v=1&id=0123456789abcdef0123456789abcdef&n=Ada%27s%20MacBook%20Pro&a=192.168.1.42&p=7878&t=AAECAwQFBgcICQoLDA0ODw";

    #[test]
    fn a_qr_image_is_one_texel_per_module_plus_a_white_border() {
        let image = QrImage::encode(URI).expect("a pairing URI encodes");
        assert!(image.modules() >= 21, "the smallest QR matrix is 21 modules: {}", image.modules());
        assert_eq!(image.texel_side(), image.modules() + 8);
    }

    #[test]
    fn the_quiet_zone_is_white_and_the_modules_use_both_colors() {
        let image = QrImage::encode(URI).expect("a pairing URI encodes");
        let side = image.texel_side() as usize;
        let rgba = rgba_of(&image);
        assert_eq!(rgba.len(), side * side * 4);
        for y in 0..side {
            for x in 0..side {
                let inside = (QUIET_ZONE_MODULES as usize..side - QUIET_ZONE_MODULES as usize).contains(&x)
                    && (QUIET_ZONE_MODULES as usize..side - QUIET_ZONE_MODULES as usize).contains(&y);
                if inside {
                    continue;
                }
                let at = (y * side + x) * 4;
                assert_eq!(&rgba[at..at + 4], &[255, 255, 255, 255], "quiet zone at {x},{y}");
            }
        }
        let (pixels, _) = rgba.as_chunks::<4>();
        assert!(pixels.iter().any(|pixel| pixel == &[0, 0, 0, 255]), "dark modules");
        assert!(pixels.iter().any(|pixel| pixel == &[255, 255, 255, 255]), "light modules");
    }

    #[test]
    fn an_overlong_payload_is_an_error_and_not_a_panic() {
        let long = "x".repeat(10_000);
        assert!(QrImage::encode(&long).is_err());
    }

    #[test]
    fn the_widget_mounts_at_its_size_with_a_label() {
        struct Scene {
            image: QrImage,
        }
        fn init() -> Scene {
            Scene { image: QrImage::encode(URI).expect("a pairing URI encodes") }
        }
        fn view(scene: &Scene, _: &mut rune::Cx<Scene>) -> El {
            el().key("root").w_full().h_full().child(qr_code(&scene.image, 200.0))
        }
        let spec = AppSpec::<Scene>::new("QR", (320.0, 320.0), init, view);
        let mut rt = App::new(spec).headless_runtime((320.0, 320.0), Env::new(true, 1.0));
        rt.frame(0.0);
        let node = rt
            .elements()
            .into_iter()
            .find(|element| element.key.as_deref() == Some("pair-qr-code"))
            .expect("the code is mounted");
        assert_eq!(node.role, "img");
        assert_eq!(node.label.as_deref(), Some("Pairing QR code"));
        assert_eq!([node.rect[2], node.rect[3]], [200.0, 200.0], "the widget is 200 points square");
    }

    /// The encoded bytes, read back through the texture's first frame.
    fn rgba_of(image: &QrImage) -> Vec<u8> {
        image.pixels().to_rgba().expect("the image was created from RGBA").2
    }
}
