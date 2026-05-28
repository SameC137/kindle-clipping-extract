# Kindle Quote Extractor

A Python utility that automatically extracts the full text of highlights/quotes from your Calibre library books, using the locations recorded in your Kindle's `My Clippings.txt`.

## How It Works
1. **Parses Clippings**: Reads your `My Clippings.txt` file to find book titles and highlight locations.
2. **Locates Books**: Searches your Calibre library for matching `.azw3` or `.mobi` books, 
3. **Extracts Quotes**: Uses precise PalmDB binary-location math to locate, decompress, and clean the exact text window for AZW3 and MOBI files (EPUB matches are cataloged but cannot be extracted via PalmDB binary mapping).

## Setup & Configuration
Open raw_binary_extractor.py and update the configuration variables at the top of the file:

```python
CALIBRE_LIBRARY_PATH = r"C:\Users\yourusername\calibre"          # Path to your Calibre library root
CLIPPINGS_FILE_PATH  = r"C:\Users\yourusername\My Clippings.txt" # Path to My Clippings.txt
OUTPUT_FILE_NAME     = "compiled_quotes.txt"                      # Output file name
```

## Running the Script
Run the script using the Calibre debugging environment:
```bash
calibre-debug raw_binary_extractor.py
```
Extracted quotes will be saved to the specified output file.
