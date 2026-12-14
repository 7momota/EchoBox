import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:shared_preferences/shared_preferences.dart';

import 'package:echobox_app/core/api/api_client.dart';
import 'package:echobox_app/core/storage/app_prefs.dart';

final sharedPrefsProvider = Provider<SharedPreferences>((ref) {
  throw UnimplementedError('sharedPrefsProvider must be overridden in main()');
});

final appPrefsProvider = Provider<AppPrefs>((ref) {
  return AppPrefs(ref.watch(sharedPrefsProvider));
});

final apiClientProvider = Provider<ApiClient>((ref) {
  return ApiClient(ref.watch(appPrefsProvider));
});

/// Bump counter to refresh Feed / Digest / Todos globally after mutations.
final feedRefreshTickProvider = StateProvider<int>((ref) => 0);
final todoRefreshTickProvider = StateProvider<int>((ref) => 0);
final digestRefreshTickProvider = StateProvider<int>((ref) => 0);
