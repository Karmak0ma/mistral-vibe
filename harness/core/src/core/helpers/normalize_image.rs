//! Normalizes an image to a size model providers accept.

use std::io::Cursor;

use base64::Engine;
use base64::engine::general_purpose::STANDARD;
use image::codecs::jpeg::JpegEncoder;
use image::imageops::FilterType;
use image::metadata::Orientation;
use image::{DynamicImage, ImageDecoder, ImageError, ImageFormat, ImageReader, RgbImage};

/// The longest image side, in pixels, kept in history.
///
/// Mistral models read at most a 1540 px side: they cut an image into 28 px
/// cells, at most 55 rows of 55 image tokens. Providers downsize a larger
/// image before their models read it, so more pixels add bytes and give the
/// model nothing. Every byte of history is also kept in the saved Session
/// state, which a host may cap, such as Temporal's payload limit on the state
/// a Session carries across continue-as-new.
///
/// Some providers also refuse a whole request that holds a larger image, and
/// the image would stay in history.
pub(crate) const MAX_IMAGE_SIDE_PX: u32 = 1540;

/// The most base64 data, in bytes, one image keeps in history.
pub(crate) const MAX_IMAGE_BASE64_BYTES: usize = 5 * 1024 * 1024;

/// The most pixels an image may have to be decoded and shrunk. Decoding and
/// shrinking a larger one would take more memory than a Session should.
const MAX_DECODED_PIXELS: u64 = 64_000_000;

/// The base64 data, in bytes, up to which `ImageEncoding::Smallest` leaves a PNG that
/// fits the side limit as it is: below it, re-encoding saves too little to lose detail.
const SMALL_IMAGE_BASE64_BYTES: usize = 1024 * 1024;

/// How a shrunk image is encoded.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) enum ImageEncoding {
    /// A JPEG stays a JPEG, and any other image becomes a PNG while that fits.
    Keep,
    /// The smaller of PNG and JPEG, also for a large PNG that fits the side limit. An
    /// image with transparent pixels stays a PNG while that fits: JPEG has none.
    Smallest,
}

/// The JPEG qualities tried, in order.
const JPEG_QUALITIES: [u8; 4] = [85, 70, 55, 40];

/// What history keeps for an image. `D` holds the image's data: base64 text
/// for a history image, raw bytes for `normalize_image_bytes`.
#[derive(Debug, PartialEq, Eq)]
pub(crate) enum NormalizedImage<D = String> {
    /// The image as it is: within the limits, or small enough although its
    /// format or size cannot be read.
    Unchanged,
    /// The image shrunk within the limits, keeping its aspect ratio and
    /// orientation.
    Replaced { data: D, mime_type: &'static str },
    /// The image is over the limits and cannot be brought within them.
    Omitted,
    /// The data starts as an image in a format the crate reads, but its header,
    /// or its pixels when it is shrunk, are corrupt or cut off: a provider
    /// refuses every request that holds it.
    Invalid,
}

/// Normalizes the base64 image `data` to at most `MAX_IMAGE_SIDE_PX` on its
/// longest side and `MAX_IMAGE_BASE64_BYTES` of base64 data; see
/// `normalize_image_bytes`.
pub(crate) fn normalize_image(data: &str) -> NormalizedImage {
    let Ok(bytes) = STANDARD.decode(data) else {
        return unreadable(data.len() <= MAX_IMAGE_BASE64_BYTES);
    };
    match normalize_image_bytes(&bytes) {
        NormalizedImage::Unchanged => NormalizedImage::Unchanged,
        NormalizedImage::Replaced { data, mime_type } => NormalizedImage::Replaced {
            data: STANDARD.encode(data),
            mime_type,
        },
        NormalizedImage::Omitted => NormalizedImage::Omitted,
        NormalizedImage::Invalid => NormalizedImage::Invalid,
    }
}

/// Normalizes the image `bytes` to at most `MAX_IMAGE_SIDE_PX` on its longest
/// side and `MAX_IMAGE_BASE64_BYTES` once base64-encoded. A Runtime uses it,
/// through the Python binding, on image bytes it puts in a completion itself,
/// so they meet the same limits as an image in history.
///
/// A PNG, JPEG, GIF or WebP image over a limit is decoded, shrunk to fit the
/// side limit, and encoded as a JPEG at decreasing quality when it was a JPEG;
/// otherwise as a PNG, or as such a JPEG when the PNG is too large. An image
/// over `MAX_DECODED_PIXELS` is omitted without being decoded. Bytes in no
/// format the crate reads are kept while they fit, as the provider may take
/// them; bytes in such a format whose header, or whose pixels when shrunk,
/// are corrupt or cut off are `Invalid`.
pub(crate) fn normalize_image_bytes(bytes: &[u8]) -> NormalizedImage<Vec<u8>> {
    shrink_image_bytes(bytes, MAX_IMAGE_SIDE_PX, ImageEncoding::Keep)
}

/// Normalizes the image `bytes` as `normalize_image_bytes` does, to at most `max_side`
/// pixels on its longest side and never more than `MAX_IMAGE_SIDE_PX`, encoded as
/// `encoding` says. A Runtime uses it on the images of a tool result before it saves
/// the result, which happens several times before history holds the image.
pub(crate) fn shrink_image_bytes(
    bytes: &[u8],
    max_side: u32,
    encoding: ImageEncoding,
) -> NormalizedImage<Vec<u8>> {
    let max_side = max_side.clamp(1, MAX_IMAGE_SIDE_PX);
    let fits_bytes = fits_base64_limit(bytes.len());
    let reader = || ImageReader::new(Cursor::new(bytes)).with_guessed_format();
    let Ok(guessed) = reader() else {
        return unreadable(fits_bytes);
    };
    // Only the header is read: a full decode of a 1540x1000 image costs 6 to 20 ms on each
    // restore. An image with a valid header and broken pixel data reaches the provider,
    // and the rejected Turn replaces it with a note.
    let (width, height) = match guessed.into_dimensions() {
        Ok(dimensions) => dimensions,
        // A `Cursor` read fails only where the data ends: the header is cut off.
        // shortcut: the JPEG and GIF readers report rare JPEG kinds (hierarchical, 12-bit, an
        // unknown Adobe transform) and GIF blocks the gif crate refuses as `Decoding`, so
        // these files are omitted too; arithmetic and lossless JPEG are `Unsupported`, kept.
        Err(ImageError::Decoding(_) | ImageError::IoError(_)) => return NormalizedImage::Invalid,
        // A format, feature or size the crate does not read, which a provider may.
        Err(_) => return unreadable(fits_bytes),
    };
    let fits_side = width.max(height) <= max_side;
    let fits = fits_side && fits_bytes;
    // Only a PNG: decoding keeps one frame, and a GIF or WebP image can have more.
    let reencodes = encoding == ImageEncoding::Smallest
        && base64::encoded_len(bytes.len(), true).is_none_or(|len| len > SMALL_IMAGE_BASE64_BYTES)
        && image::guess_format(bytes).is_ok_and(|format| format == ImageFormat::Png);
    if fits && !reencodes {
        return NormalizedImage::Unchanged;
    }
    // Unreachable for an image that fits: its sides are too short.
    if u64::from(width) * u64::from(height) > MAX_DECODED_PIXELS {
        return NormalizedImage::Omitted;
    }
    let Ok(reader) = reader() else {
        return NormalizedImage::Omitted;
    };
    let was_jpeg = reader.format() == Some(ImageFormat::Jpeg);
    let image = match decode_upright(reader) {
        Ok(image) => image,
        Err(ImageError::Decoding(_) | ImageError::IoError(_)) => return NormalizedImage::Invalid,
        Err(_) => return NormalizedImage::Omitted,
    };
    let image = if fits_side {
        image
    } else {
        image.resize(max_side, max_side, FilterType::Triangle)
    };
    if encoding == ImageEncoding::Smallest && !was_jpeg && !has_transparency(&image) {
        let png = encoded_png(&image);
        let jpeg = encoded_jpeg(&image.to_rgb8(), JPEG_QUALITIES[0]);
        let smallest = [(png, "image/png"), (jpeg, "image/jpeg")]
            .into_iter()
            .filter_map(|(data, mime_type)| data.map(|data| (data, mime_type)))
            .min_by_key(|(data, _)| data.len());
        if let Some((data, mime_type)) = smallest {
            return if fits && data.len() >= bytes.len() {
                NormalizedImage::Unchanged
            } else {
                NormalizedImage::Replaced { data, mime_type }
            };
        }
    }
    if fits {
        return NormalizedImage::Unchanged;
    }
    if !was_jpeg && let Some(data) = encoded_png(&image) {
        return NormalizedImage::Replaced {
            data,
            mime_type: "image/png",
        };
    }
    let rgb = image.to_rgb8();
    JPEG_QUALITIES
        .iter()
        .find_map(|quality| encoded_jpeg(&rgb, *quality))
        .map_or(NormalizedImage::Omitted, |data| NormalizedImage::Replaced {
            data,
            mime_type: "image/jpeg",
        })
}

fn unreadable<D>(fits_bytes: bool) -> NormalizedImage<D> {
    if fits_bytes {
        NormalizedImage::Unchanged
    } else {
        NormalizedImage::Omitted
    }
}

/// Whether `len` bytes stay within `MAX_IMAGE_BASE64_BYTES` once
/// base64-encoded.
fn fits_base64_limit(len: usize) -> bool {
    base64::encoded_len(len, true).is_some_and(|encoded| encoded <= MAX_IMAGE_BASE64_BYTES)
}

/// Decodes the image and turns it as its EXIF orientation says, which the
/// normalized copy does not carry.
fn decode_upright(reader: ImageReader<Cursor<&[u8]>>) -> image::ImageResult<DynamicImage> {
    let mut decoder = reader.into_decoder()?;
    let orientation = decoder.orientation().unwrap_or(Orientation::NoTransforms);
    let mut image = DynamicImage::from_decoder(decoder)?;
    image.apply_orientation(orientation);
    Ok(image)
}

fn has_transparency(image: &DynamicImage) -> bool {
    image.color().has_alpha() && image.to_rgba8().pixels().any(|pixel| pixel[3] < u8::MAX)
}

fn encoded_png(image: &DynamicImage) -> Option<Vec<u8>> {
    let mut encoded = Vec::new();
    image
        .write_to(&mut Cursor::new(&mut encoded), ImageFormat::Png)
        .ok()?;
    within_limit(encoded)
}

fn encoded_jpeg(image: &RgbImage, quality: u8) -> Option<Vec<u8>> {
    let mut encoded = Vec::new();
    image
        .write_with_encoder(JpegEncoder::new_with_quality(&mut encoded, quality))
        .ok()?;
    within_limit(encoded)
}

fn within_limit(encoded: Vec<u8>) -> Option<Vec<u8>> {
    fits_base64_limit(encoded.len()).then_some(encoded)
}

#[cfg(test)]
mod tests {
    use image::GrayImage;

    use super::*;

    fn png(width: u32, height: u32) -> Vec<u8> {
        let mut bytes = Vec::new();
        GrayImage::new(width, height)
            .write_to(&mut Cursor::new(&mut bytes), ImageFormat::Png)
            .expect("the test image encodes");
        bytes
    }

    /// A PNG whose pixels do not repeat, so that it is large, as a screenshot of a game is.
    fn noisy_png(width: u32, height: u32, alpha: u8) -> Vec<u8> {
        let mut state = 1_u32;
        let image = image::RgbaImage::from_fn(width, height, |x, y| {
            state = state.wrapping_mul(1_664_525).wrapping_add(1_013_904_223);
            let noise = (state >> 28) as u8;
            image::Rgba([(x / 16) as u8 + noise, (y / 16) as u8 + noise, noise, alpha])
        });
        let mut bytes = Vec::new();
        image
            .write_to(&mut Cursor::new(&mut bytes), ImageFormat::Png)
            .expect("the test image encodes");
        bytes
    }

    fn size(bytes: &[u8]) -> (u32, u32) {
        ImageReader::new(Cursor::new(bytes))
            .with_guessed_format()
            .expect("the image format is readable")
            .into_dimensions()
            .expect("the image size is readable")
    }

    /// *Prepare*: A large opaque PNG over the side limit.
    /// *Do*: Shrink it with each encoding, and to a side of its own.
    /// *Assert*: `Keep` gives a PNG and `Smallest` a smaller JPEG, both 1540 px wide; a
    /// side above the limit does not raise it.
    #[test]
    fn the_smallest_encoding_turns_a_large_png_into_a_jpeg() {
        let large = noisy_png(2000, 1000, u8::MAX);

        let kept = shrink_image_bytes(&large, MAX_IMAGE_SIDE_PX, ImageEncoding::Keep);
        let smallest = shrink_image_bytes(&large, 9999, ImageEncoding::Smallest);
        let narrow = shrink_image_bytes(&large, 800, ImageEncoding::Smallest);

        let (
            NormalizedImage::Replaced {
                data: png,
                mime_type: "image/png",
            },
            NormalizedImage::Replaced {
                data: jpeg,
                mime_type: "image/jpeg",
            },
            NormalizedImage::Replaced { data: narrow, .. },
        ) = (kept, smallest, narrow)
        else {
            panic!("the image is shrunk to a PNG and to a JPEG");
        };
        assert!(jpeg.len() < png.len());
        assert_eq!(size(&png), (1540, 770));
        assert_eq!(size(&jpeg), (1540, 770));
        assert_eq!(size(&narrow), (800, 400));
    }

    /// *Prepare*: PNGs within the side limit: a large one, a small one, and a large one
    /// with transparent pixels.
    /// *Do*: Shrink each with each encoding.
    /// *Assert*: Only `Smallest` replaces the large opaque one, at its own size.
    #[test]
    fn the_smallest_encoding_leaves_small_and_transparent_pngs() {
        let large = noisy_png(1500, 1000, u8::MAX);
        let small = png(1000, 1000);
        let transparent = noisy_png(1500, 1000, 128);
        assert!(large.len() > SMALL_IMAGE_BASE64_BYTES);

        let shrink =
            |bytes: &[u8], encoding| shrink_image_bytes(bytes, MAX_IMAGE_SIDE_PX, encoding);

        for image in [&large, &small, &transparent] {
            assert_eq!(
                shrink(image, ImageEncoding::Keep),
                NormalizedImage::Unchanged
            );
        }
        assert_eq!(
            shrink(&small, ImageEncoding::Smallest),
            NormalizedImage::Unchanged
        );
        assert_eq!(
            shrink(&transparent, ImageEncoding::Smallest),
            NormalizedImage::Unchanged
        );
        let NormalizedImage::Replaced { data, mime_type } = shrink(&large, ImageEncoding::Smallest)
        else {
            panic!("the large opaque image is replaced");
        };
        assert_eq!(mime_type, "image/jpeg");
        assert_eq!(size(&data), (1500, 1000));
    }

    ///
    /// *Prepare*: Image bytes within the limits, over the side limit, PNG
    /// magic bytes over junk, and unreadable bytes under and over the size
    /// limit.
    /// *Do*: Normalize each as bytes and as base64 data.
    /// *Assert*: Both give the same outcome: the image within the limits and
    /// the small unreadable one stay unchanged, the large one is shrunk to
    /// 1540 px, the junk PNG is invalid, and the large unreadable one is
    /// omitted.
    ///
    #[test]
    fn bytes_are_normalized_as_base64_data_is() {
        // Prepare
        let small = png(10, 10);
        let large = png(3000, 100);
        let invalid = b"\x89PNG\r\n\x1a\nnot an image".to_vec();
        let unreadable = b"not an image".to_vec();
        let too_large_to_read = vec![0; MAX_IMAGE_BASE64_BYTES];

        // Do
        let as_bytes = [&small, &large, &invalid, &unreadable, &too_large_to_read]
            .map(|bytes| normalize_image_bytes(bytes));
        let as_base64 = [&small, &large, &invalid, &unreadable, &too_large_to_read]
            .map(|bytes| normalize_image(&STANDARD.encode(bytes)));

        // Assert
        let [small, large, invalid, unreadable, too_large_to_read] = as_bytes;
        assert_eq!(small, NormalizedImage::Unchanged);
        assert_eq!(invalid, NormalizedImage::Invalid);
        assert_eq!(unreadable, NormalizedImage::Unchanged);
        assert_eq!(too_large_to_read, NormalizedImage::Omitted);
        let NormalizedImage::Replaced { data, mime_type } = large else {
            panic!("a large image is shrunk, not {large:?}");
        };
        assert_eq!(mime_type, "image/png");
        let dimensions = ImageReader::new(Cursor::new(&data))
            .with_guessed_format()
            .expect("the shrunk image format is readable")
            .into_dimensions()
            .expect("the shrunk image size is readable");
        assert_eq!(dimensions, (1540, 51));
        assert_eq!(
            as_base64,
            [
                NormalizedImage::Unchanged,
                NormalizedImage::Replaced {
                    data: STANDARD.encode(&data),
                    mime_type: "image/png",
                },
                NormalizedImage::Invalid,
                NormalizedImage::Unchanged,
                NormalizedImage::Omitted,
            ]
        );
    }
}
