// Finder entry point. The browser ticket is read from an anonymous pipe, never from a file.
#import <Cocoa/Cocoa.h>

@interface ERP : NSObject <NSApplicationDelegate>
@property(strong) NSTask *task;
@property(strong) NSPipe *input;
@property(strong) NSPipe *output;
@property(strong) NSMutableData *buffer;
@property BOOL quitting;
@end

@implementation ERP
- (void)fail {
    if (self.quitting) return;
    self.quitting = YES;
    NSAlert *alert = [NSAlert new];
    alert.messageText = @"Не вдалося відкрити ERP";
    alert.informativeText = @"Перевірте, чи вже запущено ERP, і чи доступні файли програми та PostgreSQL 16. Збережені дані залиште на місці.";
    [alert runModal];
    [NSApp terminate:nil];
}
- (void)readData:(NSData *)data {
    if (self.quitting) return;
    [self.buffer appendData:data];
    if (self.buffer.length > 512) { [self fail]; return; }
    while (self.buffer.length) {
        NSRange line = [self.buffer rangeOfData:[@"\n" dataUsingEncoding:NSUTF8StringEncoding]
                                      options:0 range:NSMakeRange(0, self.buffer.length)];
        if (line.location == NSNotFound) break;
        NSString *text = [[NSString alloc] initWithData:[self.buffer subdataWithRange:NSMakeRange(0, line.location)]
                                                encoding:NSUTF8StringEncoding];
        [self.buffer replaceBytesInRange:NSMakeRange(0, NSMaxRange(line)) withBytes:NULL length:0];
        if (!text || [text rangeOfString:@"^http://127\\.0\\.0\\.1:[0-9]{1,5}/#[A-Za-z0-9_-]{43}$"
                                 options:NSRegularExpressionSearch].location == NSNotFound
                || ![NSWorkspace.sharedWorkspace openURL:[NSURL URLWithString:text]]) {
            [self fail]; return;
        }
    }
}
- (void)reveal:(NSMenuItem *)sender {
    NSString *base = [NSHomeDirectory() stringByAppendingPathComponent:@"Library/Application Support/ERP UA/Office"];
    NSString *file = [base stringByAppendingPathComponent:sender.tag == 1 ? @"Backups" : @"recovery.key"];
    if (![NSFileManager.defaultManager fileExistsAtPath:file]) {
        NSAlert *alert = [NSAlert new];
        alert.messageText = @"Файл ще не створено";
        alert.informativeText = @"Увійдіть у власне підприємство та відкрийте Налаштування → Резервні копії.";
        [alert runModal];
        return;
    }
    NSURL *url = [NSURL fileURLWithPath:file];
    if (sender.tag == 1) [NSWorkspace.sharedWorkspace openURL:url];
    else [NSWorkspace.sharedWorkspace activateFileViewerSelectingURLs:@[url]];
}
- (NSMenu *)applicationDockMenu:(NSApplication *)application {
    NSMenu *menu = [NSMenu new];
    [self addTools:menu];
    return menu;
}
- (void)addTools:(NSMenu *)menu {
    NSMenuItem *copies = [menu addItemWithTitle:@"Показати резервні копії" action:@selector(reveal:) keyEquivalent:@""];
    copies.target = self;
    copies.tag = 1;
    NSMenuItem *key = [menu addItemWithTitle:@"Показати ключ відновлення" action:@selector(reveal:) keyEquivalent:@""];
    key.target = self;
    key.tag = 2;
}
- (void)show:(id)sender {
    if (!self.task.running || self.quitting) return;
    @try {
        [self.input.fileHandleForWriting writeData:[@"open\n" dataUsingEncoding:NSUTF8StringEncoding]];
    } @catch (NSException *exception) { [self fail]; }
}
- (BOOL)applicationShouldHandleReopen:(NSApplication *)app hasVisibleWindows:(BOOL)visible {
    [self show:nil];
    return YES;
}
- (void)applicationDidFinishLaunching:(NSNotification *)note {
    NSMenu *bar = [NSMenu new];
    NSMenuItem *app = [NSMenuItem new];
    [bar addItem:app];
    NSMenu *menu = [[NSMenu alloc] initWithTitle:@"ERP"];
    [menu addItemWithTitle:@"Відкрити ERP" action:@selector(show:) keyEquivalent:@"o"].target = self;
    [self addTools:menu];
    [menu addItem:NSMenuItem.separatorItem];
    [menu addItemWithTitle:@"Завершити ERP" action:@selector(terminate:) keyEquivalent:@"q"];
    app.submenu = menu;
    NSApp.mainMenu = bar;

    NSString *home = NSHomeDirectory();
    NSString *python = [home stringByAppendingPathComponent:@"Library/Application Support/ERP UA/Runtime/bin/python"];
    self.buffer = [NSMutableData new];
    self.input = [NSPipe pipe];
    self.output = [NSPipe pipe];
    self.task = [NSTask new];
    self.task.executableURL = [NSURL fileURLWithPath:python];
    self.task.currentDirectoryURL = [NSBundle.mainBundle.resourceURL URLByAppendingPathComponent:@"erp"];
    self.task.arguments = @[@"-B", @"-s", @"-m", @"scripts.first_run", @"--desktop",
                            @"--pg-bin", @"/opt/homebrew/opt/postgresql@16/bin"];
    self.task.environment = @{@"HOME":home, @"PATH":@"/opt/homebrew/bin:/usr/bin:/bin",
                              @"LC_ALL":@"C", @"PYTHONNOUSERSITE":@"1"};
    self.task.standardInput = self.input;
    self.task.standardOutput = self.output;
    self.task.standardError = NSFileHandle.fileHandleWithNullDevice;
    __weak ERP *weak = self;
    self.output.fileHandleForReading.readabilityHandler = ^(NSFileHandle *handle) {
        NSData *data = handle.availableData;
        if (!data.length) { handle.readabilityHandler = nil; return; }
        dispatch_async(dispatch_get_main_queue(), ^{ [weak readData:data]; });
    };
    self.task.terminationHandler = ^(NSTask *task) {
        dispatch_async(dispatch_get_main_queue(), ^{ [weak fail]; });
    };
    if (![self.task launchAndReturnError:nil]) [self fail];
}
- (void)applicationWillTerminate:(NSNotification *)note {
    self.quitting = YES;
    if (self.task.running) {
        [self.input.fileHandleForWriting closeFile];
        [self.task waitUntilExit];
    }
}
@end

int main(void) {
    @autoreleasepool {
        NSApplication *application = NSApplication.sharedApplication;
        ERP *delegate = [ERP new];
        application.delegate = delegate;
        [application setActivationPolicy:NSApplicationActivationPolicyRegular];
        [application run];
    }
    return 0;
}
