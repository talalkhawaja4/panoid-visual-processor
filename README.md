# Panoid Visual Processing & Mosaicing (Demo)

A pipeline for downloading, processing, and mosaicing high-resolution street-view imagery from public sources.

## Features
- **Bulk Imagery Retrieval:** Automated client for downloading bulk imagery based on coordinate arrays.
- **Visual Mosaicing:** Merges individual imagery tiles into high-resolution panoramas, enabling wide-angle feature identification.
- **Data Detail Mapping:** Maps visual panorama metadata to structured JSON, maintaining geolocation integrity.

## Technical Challenges
- **The Challenge:** High-resolution panoramas are massive; storing and processing them locally is storage-intensive.
- **The Solution:** Implemented an on-the-fly processing pipeline that generates low-res thumbnails for rapid review and only stores full-res assets for validated prospects.
