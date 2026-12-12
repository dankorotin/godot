/**************************************************************************/
/*  godot_view_controller.mm                                              */
/**************************************************************************/
/*                         This file is part of:                          */
/*                             GODOT ENGINE                               */
/*                        https://godotengine.org                         */
/**************************************************************************/
/* Copyright (c) 2014-present Godot Engine contributors (see AUTHORS.md). */
/* Copyright (c) 2007-2014 Juan Linietsky, Ariel Manzur.                  */
/*                                                                        */
/* Permission is hereby granted, free of charge, to any person obtaining  */
/* a copy of this software and associated documentation files (the        */
/* "Software"), to deal in the Software without restriction, including    */
/* without limitation the rights to use, copy, modify, merge, publish,    */
/* distribute, sublicense, and/or sell copies of the Software, and to     */
/* permit persons to whom the Software is furnished to do so, subject to  */
/* the following conditions:                                              */
/*                                                                        */
/* The above copyright notice and this permission notice shall be         */
/* included in all copies or substantial portions of the Software.        */
/*                                                                        */
/* THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND,        */
/* EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF     */
/* MERCHANTABILITY, FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. */
/* IN NO EVENT SHALL THE AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY   */
/* CLAIM, DAMAGES OR OTHER LIABILITY, WHETHER IN AN ACTION OF CONTRACT,   */
/* TORT OR OTHERWISE, ARISING FROM, OUT OF OR IN CONNECTION WITH THE      */
/* SOFTWARE OR THE USE OR OTHER DEALINGS IN THE SOFTWARE.                 */
/**************************************************************************/

#import "godot_view_controller.h"

#include "core/config/project_settings.h"
#include "core/input/input.h"
#include "core/input/input_event.h"
#import "drivers/apple_embedded/display_server_apple_embedded.h"
#ifdef TVOS_ENABLED
#import "drivers/apple_embedded/godot_keyboard_input_field.h"
#else
#import "drivers/apple_embedded/godot_keyboard_input_view.h"
#endif
#import "drivers/apple_embedded/godot_view_apple_embedded.h"
#import "drivers/apple_embedded/godot_view_renderer.h"
#import "drivers/apple_embedded/key_mapping_apple_embedded.h"
#import "drivers/apple_embedded/os_apple_embedded.h"
#include "scene/main/scene_tree.h"
#include "servers/camera/camera_server.h"

#import <AVFoundation/AVFoundation.h>
#import <GameController/GameController.h>
#import <objc/runtime.h>

@interface GDTViewController () <GDTViewDelegate> {
#ifdef TVOS_ENABLED
	// The stick position last sent for the remote's touch, and whether a
	// nonzero one is out that lifting must zero. Compared so a touch held
	// still sends nothing more.
	float _stick_last_x;
	float _stick_last_y;
	bool _stick_down;
#endif
}

@property(strong, nonatomic) GDTViewRenderer *renderer;
#ifdef TVOS_ENABLED
@property(strong, nonatomic) GDTKeyboardInputField *keyboardView;
#else
@property(strong, nonatomic) GDTKeyboardInputView *keyboardView;
#endif

@property(strong, nonatomic) UIView *godotLoadingOverlay;

@end

@implementation GDTViewController

- (GDTView *)godotView {
	return (GDTView *)self.view;
}

- (void)pressesBegan:(NSSet<UIPress *> *)presses withEvent:(UIPressesEvent *)event {
#ifdef TVOS_ENABLED
	// Menu pairs with the pressesEnded branch below: when the app quits on
	// go-back, UIKit must see began as well or it drops the ended and the
	// app never suspends. (On tvOS the Escape key reports as Menu too.)
	for (UIPress *press in presses) {
		if (press.type == UIPressTypeMenu) {
			SceneTree *scene = SceneTree::get_singleton();
			if (scene && scene->is_quit_on_go_back()) {
				[super pressesBegan:presses withEvent:event];
				return;
			}
			// The game holds Menu itself: down as the Menu key now, up with
			// the go-back request in pressesEnded, so taps and holds tell
			// apart. Every Menu press, whatever key the system hangs on it
			// (a hardware Escape reports as Menu too, and acts as one).
			if (DisplayServerAppleEmbedded::get_singleton()) {
				DisplayServerAppleEmbedded::get_singleton()->key(Key::MENU, 0, Key::MENU, Key::MENU, 0, true, KeyLocation::UNSPECIFIED);
			}
			break;
		}
	}
#else
	[super pressesBegan:presses
			  withEvent:event];
#endif

	if (!DisplayServerAppleEmbedded::get_singleton() || DisplayServerAppleEmbedded::get_singleton()->is_keyboard_active()) {
		return;
	}
#ifdef TVOS_ENABLED
	// Dedicated Siri Remote support: the remote arrives as UIPresses (clicks,
	// swipes, and buttons), synthesized to keys here on both simulator and
	// device. SDL's Siri-remote-as-joystick is disabled (see
	// SDL_HINT_TV_REMOTE_AS_JOYSTICK in JoypadSDL), otherwise every press
	// would report twice - and a doubled pause toggles play state twice,
	// which is no toggle at all. Presses without a key come from the remote
	// rather than a hardware keyboard; non-remote gamepads still arrive
	// through SDL as joysticks. Menu is handled below. Play/Pause becomes
	// MEDIAPLAY, the key games bind for pausing (SPACE would drop whatever
	// the action button drops).
	for (UIPress *press in presses) {
		if (press.key != nil) {
			continue;
		}
		Key key = Key::NONE;
		switch (press.type) {
			case UIPressTypeUpArrow:
				key = Key::UP;
				break;
			case UIPressTypeDownArrow:
				key = Key::DOWN;
				break;
			case UIPressTypeLeftArrow:
				key = Key::LEFT;
				break;
			case UIPressTypeRightArrow:
				key = Key::RIGHT;
				break;
			case UIPressTypeSelect:
				key = Key::ENTER;
				break;
			case UIPressTypePlayPause:
				key = Key::MEDIAPLAY;
				break;
			default:
				break;
		}
		if (key != Key::NONE) {
			DisplayServerAppleEmbedded::get_singleton()->key(key, 0, key, key, 0, true, KeyLocation::UNSPECIFIED);
		}
	}
#endif
	if (@available(iOS 13.4, *)) {
		for (UIPress *press in presses) {
			// Menu is synthesized as the Menu key above; it must never
			// double as whatever key the system hangs on the press.
			if (press.type == UIPressTypeMenu) {
				continue;
			}
			String u32lbl = String::utf8([press.key.charactersIgnoringModifiers UTF8String]);
			String u32text = String::utf8([press.key.characters UTF8String]);
			Key key = KeyMappingAppleEmbedded::remap_key(press.key.keyCode);

			if (press.key.keyCode == 0 && u32text.is_empty() && u32lbl.is_empty()) {
				continue;
			}

			char32_t us = 0;
			if (!u32lbl.is_empty() && !u32lbl.begins_with("UIKey")) {
				us = u32lbl[0];
			}

			KeyLocation location = KeyMappingAppleEmbedded::key_location(press.key.keyCode);

			if (!u32text.is_empty() && !u32text.begins_with("UIKey")) {
				for (int i = 0; i < u32text.length(); i++) {
					const char32_t c = u32text[i];
					DisplayServerAppleEmbedded::get_singleton()->key(fix_keycode(us, key), c, fix_key_label(us, key), key, press.key.modifierFlags, true, location);
				}
			} else {
				DisplayServerAppleEmbedded::get_singleton()->key(fix_keycode(us, key), 0, fix_key_label(us, key), key, press.key.modifierFlags, true, location);
			}
		}
	}
}

- (void)pressesEnded:(NSSet<UIPress *> *)presses withEvent:(UIPressesEvent *)event {
#ifdef TVOS_ENABLED
	for (UIPress *press in presses) {
		if (press.type == UIPressTypeMenu) {
			SceneTree *scene = SceneTree::get_singleton();
			if (scene && scene->is_quit_on_go_back()) {
				// Let UIKit process the event. NOTE: on current tvOS a
				// short Menu press at the app root is a system no-op (even
				// an app with no presses overrides stays foreground); the
				// user leaves via the TV/Home button, which suspends the
				// app without involving this code.
				[super pressesEnded:presses withEvent:event];
			} else if (DisplayServerAppleEmbedded::get_singleton()) {
				DisplayServerAppleEmbedded::get_singleton()->key(Key::MENU, 0, Key::MENU, Key::MENU, 0, false, KeyLocation::UNSPECIFIED);
				DisplayServerAppleEmbedded::get_singleton()->send_window_event(DisplayServerEnums::WINDOW_EVENT_GO_BACK_REQUEST);
			}
			return;
		}
	}
#else
	[super pressesEnded:presses
			  withEvent:event];
#endif

	if (!DisplayServerAppleEmbedded::get_singleton() || DisplayServerAppleEmbedded::get_singleton()->is_keyboard_active()) {
		return;
	}
#ifdef TVOS_ENABLED
	for (UIPress *press in presses) {
		if (press.key != nil) {
			continue;
		}
		Key key = Key::NONE;
		switch (press.type) {
			case UIPressTypeUpArrow:
				key = Key::UP;
				break;
			case UIPressTypeDownArrow:
				key = Key::DOWN;
				break;
			case UIPressTypeLeftArrow:
				key = Key::LEFT;
				break;
			case UIPressTypeRightArrow:
				key = Key::RIGHT;
				break;
			case UIPressTypeSelect:
				key = Key::ENTER;
				break;
			case UIPressTypePlayPause:
				key = Key::MEDIAPLAY;
				break;
			default:
				break;
		}
		if (key != Key::NONE) {
			DisplayServerAppleEmbedded::get_singleton()->key(key, 0, key, key, 0, false, KeyLocation::UNSPECIFIED);
		}
	}
#endif
	if (@available(iOS 13.4, *)) {
		for (UIPress *press in presses) {
			// Menu is synthesized as the Menu key above; it must never
			// double as whatever key the system hangs on the press.
			if (press.type == UIPressTypeMenu) {
				continue;
			}
			String u32lbl = String::utf8([press.key.charactersIgnoringModifiers UTF8String]);
			Key key = KeyMappingAppleEmbedded::remap_key(press.key.keyCode);

			if (press.key.keyCode == 0 && u32lbl.is_empty()) {
				continue;
			}

			char32_t us = 0;
			if (!u32lbl.is_empty() && !u32lbl.begins_with("UIKey")) {
				us = u32lbl[0];
			}

			KeyLocation location = KeyMappingAppleEmbedded::key_location(press.key.keyCode);

			DisplayServerAppleEmbedded::get_singleton()->key(fix_keycode(us, key), 0, fix_key_label(us, key), key, press.key.modifierFlags, false, location);
		}
	}
}

#ifdef TVOS_ENABLED
- (void)pressesCancelled:(NSSet<UIPress *> *)presses withEvent:(UIPressesEvent *)event {
	// The system stole the presses (Siri, Control Center, app resigning);
	// pressesEnded will not follow. Release every synthesized remote key so
	// none stays stuck down. Spare key-ups for keys that are not down are
	// harmless.
	if (!DisplayServerAppleEmbedded::get_singleton()) {
		return;
	}
	const Key keys[] = { Key::UP, Key::DOWN, Key::LEFT, Key::RIGHT, Key::ENTER, Key::MEDIAPLAY, Key::MENU };
	for (size_t i = 0; i < sizeof(keys) / sizeof(keys[0]); i++) {
		DisplayServerAppleEmbedded::get_singleton()->key(keys[i], 0, keys[i], keys[i], 0, false, KeyLocation::UNSPECIFIED);
	}
#ifdef TVOS_ENABLED
	[self godot_zero_remote_stick];
#endif
}
#endif

- (void)loadView {
	GDTView *view = GDTViewCreate();
	GDTViewRenderer *renderer = [[GDTViewRenderer alloc] init];

	self.renderer = renderer;
	self.view = view;

	view.renderer = self.renderer;
	view.delegate = self;
}

- (instancetype)initWithNibName:(NSString *)nibNameOrNil bundle:(NSBundle *)nibBundleOrNil {
	self = [super initWithNibName:nibNameOrNil bundle:nibBundleOrNil];

	if (self) {
		[self godot_commonInit];
	}

	return self;
}

- (instancetype)initWithCoder:(NSCoder *)coder {
	self = [super initWithCoder:coder];

	if (self) {
		[self godot_commonInit];
	}

	return self;
}

- (void)godot_commonInit {
	// Initialize view controller values.
#ifdef TVOS_ENABLED
	// GDTViewController is a GCEventViewController on tvOS. With user
	// interaction enabled (the default) it consumes the Menu button as a
	// controller pause event, so Menu can never suspend the app - even when
	// pressesBegan/pressesEnded forward it to super for quit_on_go_back.
	// Disable it: Menu then reaches the system default (suspend at root),
	// MFi controllers are unaffected (SDL reads GCController directly), and
	// Godot's UI does not use UIKit focus anyway.
	self.controllerUserInteractionEnabled = NO;
#endif
}

- (void)didReceiveMemoryWarning {
	[super didReceiveMemoryWarning];
	print_verbose("Did receive memory warning!");
}

- (void)viewDidLoad {
	[super viewDidLoad];

	[self observeKeyboard];
	[self displayLoadingOverlay];
#ifdef TVOS_ENABLED
	[self godot_setupRemoteStick];
#endif

#ifndef TVOS_ENABLED
	[self setNeedsUpdateOfScreenEdgesDeferringSystemGestures];
#endif
}

#ifdef TVOS_ENABLED
// The touch steers like the stick the remote used to be: where the finger
// sits on the pad becomes the left stick, corners and all, so rounds walk
// the held way with a fine aim and menus step through the stick bindings
// of the ui actions. Read from the Siri Remote's own dpad, absolute -
// holding a corner walks it with no drag first. The stick is nobody's
// pad: it rides device -3, the remote's own seat,
// which plain actions hear and no pad's scoped copy does. Clicks stay
// keys (pressesBegan), so nothing arrives twice. A lift zeroes it, as
// does unplugging (and the cancelled-presses path); a zero-duration
// touch watcher backs the lift, so a missed up can never walk forever.
static const int GODOT_TV_REMOTE_STICK_DEVICE = -3;

- (void)godot_setupRemoteStick {
	[[NSNotificationCenter defaultCenter] addObserver:self
											 selector:@selector(godot_remoteControllersChanged:)
												 name:GCControllerDidConnectNotification
											   object:nil];
	[[NSNotificationCenter defaultCenter] addObserver:self
											 selector:@selector(godot_remoteControllersChanged:)
												 name:GCControllerDidDisconnectNotification
											   object:nil];
	UILongPressGestureRecognizer *touch = [[UILongPressGestureRecognizer alloc]
			initWithTarget:self
					action:@selector(godot_remoteTouch:)];
	touch.minimumPressDuration = 0;
	touch.cancelsTouchesInView = NO;
	[self.view addGestureRecognizer:touch];
	_stick_last_x = 0.0f;
	_stick_last_y = 0.0f;
	_stick_down = false;
	[self godot_attachRemoteStick];
}

- (void)godot_remoteControllersChanged:(NSNotification *)notification {
	[self godot_zero_remote_stick];
	[self godot_attachRemoteStick];
}

- (void)godot_attachRemoteStick {
	for (GCController *controller in [GCController controllers]) {
		GCMicroGamepad *pad = controller.microGamepad;
		if (pad == nil || controller.extendedGamepad != nil) {
			continue; // The Siri Remote has a micro pad and no full one.
		}
		__weak typeof(self) weakSelf = self;
		pad.dpad.valueChangedHandler = ^(GCControllerDirectionPad *dpad, float xValue, float yValue) {
			[weakSelf godot_remoteStickMovedX:xValue y:-yValue];
		};
	}
}

- (void)godot_send_remote_stick:(float)x y:(float)y {
	Input *input = Input::get_singleton();
	if (input == nullptr) {
		return;
	}
	const JoyAxis axes[2] = { JoyAxis::LEFT_X, JoyAxis::LEFT_Y };
	const float values[2] = { x, y };
	for (int i = 0; i < 2; i++) {
		Ref<InputEventJoypadMotion> motion;
		motion.instantiate();
		motion->set_device(GODOT_TV_REMOTE_STICK_DEVICE);
		motion->set_axis(axes[i]);
		motion->set_axis_value(values[i]);
		input->parse_input_event(motion);
	}
	_stick_last_x = x;
	_stick_last_y = y;
	_stick_down = (x != 0.0f || y != 0.0f);
}

- (void)godot_zero_remote_stick {
	if (!_stick_down) {
		return;
	}
	[self godot_send_remote_stick:0.0f y:0.0f];
}

- (void)godot_remoteStickMovedX:(float)x y:(float)y {
	if (fabsf(x - _stick_last_x) > 0.01f || fabsf(y - _stick_last_y) > 0.01f) {
		[self godot_send_remote_stick:x y:y];
	} else {
		_stick_down = (x != 0.0f || y != 0.0f);
	}
}

- (void)godot_remoteTouch:(UILongPressGestureRecognizer *)recognizer {
	if (recognizer.state == UIGestureRecognizerStateEnded ||
			recognizer.state == UIGestureRecognizerStateCancelled ||
			recognizer.state == UIGestureRecognizerStateFailed) {
		[self godot_zero_remote_stick];
	}
}
#endif

- (void)viewDidAppear:(BOOL)animated {
	[super viewDidAppear:animated];
	[self.godotView startRendering];
#ifdef IOS_ENABLED
	[self propagateUIPreferencesToRootViewController];
#endif
}

- (void)viewDidDisappear:(BOOL)animated {
	[self.godotView stopRendering];
	[super viewDidDisappear:animated];
}

- (void)observeKeyboard {
	print_verbose("Setting up keyboard input view.");
#ifdef TVOS_ENABLED
	self.keyboardView = [GDTKeyboardInputField new];
#else
	self.keyboardView = [GDTKeyboardInputView new];
#endif
	[self.view addSubview:self.keyboardView];

#ifndef TVOS_ENABLED
	// tvOS has no keyboard show/hide notifications; the system input UI takes
	// over the screen instead. Text still flows through the input view below.
	print_verbose("Adding observer for keyboard show/hide.");
	[[NSNotificationCenter defaultCenter]
			addObserver:self
			   selector:@selector(keyboardOnScreen:)
				   name:UIKeyboardDidShowNotification
				 object:nil];
	[[NSNotificationCenter defaultCenter]
			addObserver:self
			   selector:@selector(keyboardHidden:)
				   name:UIKeyboardDidHideNotification
				 object:nil];
#endif // TVOS_ENABLED
}

- (void)displayLoadingOverlay {
#if !defined(VISIONOS_ENABLED)
	NSBundle *bundle = [NSBundle mainBundle];
	NSString *storyboardName = @"Launch Screen";

	if ([bundle pathForResource:storyboardName ofType:@"storyboardc"] == nil) {
		return;
	}

	UIStoryboard *launchStoryboard = [UIStoryboard storyboardWithName:storyboardName bundle:bundle];

	UIViewController *controller = [launchStoryboard instantiateInitialViewController];
	self.godotLoadingOverlay = controller.view;
	self.godotLoadingOverlay.frame = self.view.bounds;
	self.godotLoadingOverlay.autoresizingMask = UIViewAutoresizingFlexibleHeight | UIViewAutoresizingFlexibleWidth;

	[self.view addSubview:self.godotLoadingOverlay];
#endif
}

- (BOOL)godotViewFinishedSetup:(GDTView *)view {
	[self.godotLoadingOverlay removeFromSuperview];
	self.godotLoadingOverlay = nil;

// tvOS has no orientation changes, and UIKit orientation APIs are unavailable there.
#if !defined(TVOS_ENABLED)
#if defined(VISIONOS_ENABLED)
	UIInterfaceOrientation orientation = self.view.window.windowScene.effectiveGeometry.interfaceOrientation;
#else
	UIInterfaceOrientation orientation = self.view.window.windowScene.interfaceOrientation;
#endif
	int out = DisplayServerEnums::SENSOR_ORIENTATION_UNDEFINED;
	if (UIInterfaceOrientationIsPortrait(orientation)) {
		out = DisplayServerEnums::SENSOR_ORIENTATION_PORTRAIT;
	} else if (UIInterfaceOrientationIsLandscape(orientation)) {
		out = DisplayServerEnums::SENSOR_ORIENTATION_LANDSCAPE;
	}
	DisplayServerAppleEmbedded::get_singleton()->emit_signal(SNAME("orientation_changed"), out);
#endif

	return YES;
}

- (void)dealloc {
	self.keyboardView = nil;

	self.renderer = nil;

	if (self.godotLoadingOverlay) {
		[self.godotLoadingOverlay removeFromSuperview];
		self.godotLoadingOverlay = nil;
	}

	[[NSNotificationCenter defaultCenter] removeObserver:self];
}

// Propagate UI preferences to the root VC (the SwiftUI hosting controller doesn't delegate these).
#ifdef IOS_ENABLED
- (void)propagateUIPreferencesToRootViewController {
	UIViewController *rootVC = self.view.window.rootViewController;
	if (!rootVC || rootVC == self) {
		return;
	}

	Class rootClass = [rootVC class];

	SEL selectors[] = {
		@selector(preferredScreenEdgesDeferringSystemGestures),
		@selector(prefersHomeIndicatorAutoHidden),
		@selector(prefersStatusBarHidden),
		@selector(shouldAutorotate),
		@selector(supportedInterfaceOrientations),
	};

	for (SEL sel : selectors) {
		Method method = class_getInstanceMethod([GDTViewController class], sel);
		if (!class_addMethod(rootClass, sel, method_getImplementation(method), method_getTypeEncoding(method))) {
			method_setImplementation(class_getInstanceMethod(rootClass, sel), method_getImplementation(method));
		}
	}

	[rootVC setNeedsUpdateOfScreenEdgesDeferringSystemGestures];
	[rootVC setNeedsUpdateOfHomeIndicatorAutoHidden];
	[rootVC setNeedsStatusBarAppearanceUpdate];
}
#endif

// MARK: Orientation

#ifdef IOS_ENABLED
- (void)viewWillTransitionToSize:(CGSize)size withTransitionCoordinator:(id<UIViewControllerTransitionCoordinator>)coordinator {
	[super viewWillTransitionToSize:size withTransitionCoordinator:coordinator];

	[coordinator animateAlongsideTransition:nil
								 completion:^(id<UIViewControllerTransitionCoordinatorContext> context) {
									 // Get the new interface orientation after rotation completes (iOS only)
									 UIInterfaceOrientation orientation = self.view.window.windowScene.interfaceOrientation;

									 // Notify camera server of orientation change
									 CameraServer *camera_server = CameraServer::get_singleton();
									 if (camera_server) {
										 camera_server->handle_display_rotation_change((int)orientation);
									 }

									 DisplayServer *display_server = DisplayServer::get_singleton();
									 if (display_server) {
										 int out = DisplayServerEnums::SENSOR_ORIENTATION_UNDEFINED;
										 if (UIInterfaceOrientationIsPortrait(orientation)) {
											 out = DisplayServerEnums::SENSOR_ORIENTATION_PORTRAIT;
										 } else if (UIInterfaceOrientationIsLandscape(orientation)) {
											 out = DisplayServerEnums::SENSOR_ORIENTATION_LANDSCAPE;
										 }
										 display_server->emit_signal("orientation_changed", out);
									 }
								 }];
}
#endif

- (UIRectEdge)preferredScreenEdgesDeferringSystemGestures {
	if (GLOBAL_GET("display/window/ios/suppress_ui_gesture")) {
		return UIRectEdgeAll;
	} else {
		return UIRectEdgeNone;
	}
}

- (BOOL)shouldAutorotate {
	if (!DisplayServerAppleEmbedded::get_singleton()) {
		return NO;
	}

	switch (DisplayServerAppleEmbedded::get_singleton()->screen_get_orientation(DisplayServerEnums::SCREEN_OF_MAIN_WINDOW)) {
		case DisplayServerEnums::SCREEN_SENSOR:
		case DisplayServerEnums::SCREEN_SENSOR_LANDSCAPE:
		case DisplayServerEnums::SCREEN_SENSOR_PORTRAIT:
			return YES;
		default:
			return NO;
	}
}

- (UIInterfaceOrientationMask)supportedInterfaceOrientations {
	if (!DisplayServerAppleEmbedded::get_singleton()) {
		return UIInterfaceOrientationMaskAll;
	}

	switch (DisplayServerAppleEmbedded::get_singleton()->screen_get_orientation(DisplayServerEnums::SCREEN_OF_MAIN_WINDOW)) {
		case DisplayServerEnums::SCREEN_PORTRAIT:
			return UIInterfaceOrientationMaskPortrait;
		case DisplayServerEnums::SCREEN_REVERSE_LANDSCAPE:
			if (UIDevice.currentDevice.userInterfaceIdiom == UIUserInterfaceIdiomPad) {
				return UIInterfaceOrientationMaskLandscapeLeft;
			} else {
				return UIInterfaceOrientationMaskLandscapeRight;
			}
		case DisplayServerEnums::SCREEN_REVERSE_PORTRAIT:
			return UIInterfaceOrientationMaskPortraitUpsideDown;
		case DisplayServerEnums::SCREEN_SENSOR_LANDSCAPE:
			return UIInterfaceOrientationMaskLandscape;
		case DisplayServerEnums::SCREEN_SENSOR_PORTRAIT:
			return UIInterfaceOrientationMaskPortrait | UIInterfaceOrientationMaskPortraitUpsideDown;
		case DisplayServerEnums::SCREEN_SENSOR:
			return UIInterfaceOrientationMaskAll;
		case DisplayServerEnums::SCREEN_LANDSCAPE:
			if (UIDevice.currentDevice.userInterfaceIdiom == UIUserInterfaceIdiomPad) {
				return UIInterfaceOrientationMaskLandscapeRight;
			} else {
				return UIInterfaceOrientationMaskLandscapeLeft;
			}
	}
}

- (BOOL)prefersStatusBarHidden {
	if (GLOBAL_GET("display/window/ios/hide_status_bar")) {
		return YES;
	} else {
		return NO;
	}
}

- (BOOL)prefersHomeIndicatorAutoHidden {
	if (GLOBAL_GET("display/window/ios/hide_home_indicator")) {
		return YES;
	} else {
		return NO;
	}
}

// MARK: Keyboard

#ifndef TVOS_ENABLED
- (void)keyboardOnScreen:(NSNotification *)notification {
	NSDictionary *info = notification.userInfo;
	NSValue *value = info[UIKeyboardFrameEndUserInfoKey];

	CGRect rawFrame = [value CGRectValue];
	CGRect keyboardFrame = [self.view convertRect:rawFrame fromView:nil];

	if (DisplayServerAppleEmbedded::get_singleton()) {
		DisplayServerAppleEmbedded::get_singleton()->virtual_keyboard_set_height(keyboardFrame.size.height);
	}
}

- (void)keyboardHidden:(NSNotification *)notification {
	if (DisplayServerAppleEmbedded::get_singleton()) {
		DisplayServerAppleEmbedded::get_singleton()->virtual_keyboard_set_height(0);
	}
}
#endif // TVOS_ENABLED

@end
