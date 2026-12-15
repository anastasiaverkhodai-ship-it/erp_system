// Render the same two-column mark as the ERP sign-in screen for Finder.
#import <Cocoa/Cocoa.h>

int main(int argc, const char *argv[]) {
    if (argc != 2) return 1;
    for (int size = 16; size <= 512; size *= 2) {
        if (size == 64) continue;
        for (int scale = 1; scale <= 2; scale++) @autoreleasepool {
            int side = size * scale;
            NSBitmapImageRep *image = [[NSBitmapImageRep alloc] initWithBitmapDataPlanes:NULL
                pixelsWide:side pixelsHigh:side bitsPerSample:8 samplesPerPixel:4 hasAlpha:YES
                isPlanar:NO colorSpaceName:NSDeviceRGBColorSpace bytesPerRow:0 bitsPerPixel:32];
            NSGraphicsContext *context = [NSGraphicsContext graphicsContextWithBitmapImageRep:image];
            [NSGraphicsContext saveGraphicsState];
            NSGraphicsContext.currentContext = context;
            NSAffineTransform *transform = [NSAffineTransform transform];
            [transform scaleBy:side / 1024.0];
            [transform concat];
            NSGradient *fill = [[NSGradient alloc] initWithStartingColor:
                [NSColor colorWithSRGBRed:0.02 green:0.33 blue:0.29 alpha:1]
                endingColor:[NSColor colorWithSRGBRed:0.04 green:0.59 blue:0.46 alpha:1]];
            [fill drawInBezierPath:[NSBezierPath bezierPathWithRoundedRect:NSMakeRect(87,87,850,850)
                xRadius:193 yRadius:193] angle:75];
            for (int bar = 0; bar < 2; bar++) {
                [NSGraphicsContext saveGraphicsState];
                transform = [NSAffineTransform transform];
                [transform translateXBy:bar ? 552 : 299 yBy:262];
                NSAffineTransformStruct matrix = {1,0.46,0,1,0,0};
                NSAffineTransform *skew = [NSAffineTransform transform];
                skew.transformStruct = matrix;
                [transform concat];
                [skew concat];
                [(bar ? NSColor.whiteColor : [NSColor colorWithSRGBRed:0.65 green:0.96 blue:0.83 alpha:1]) setFill];
                [[NSBezierPath bezierPathWithRoundedRect:NSMakeRect(0,0,173,bar ? 462 : 296)
                    xRadius:35 yRadius:35] fill];
                [NSGraphicsContext restoreGraphicsState];
            }
            [NSGraphicsContext restoreGraphicsState];
            NSString *file = [NSString stringWithFormat:@"%s/icon_%dx%d%@.png", argv[1], size, size, scale==1?@"":@"@2x"];
            if (![[image representationUsingType:NSBitmapImageFileTypePNG properties:@{}]
                    writeToFile:file atomically:YES]) return 2;
        }
    }
    return 0;
}
