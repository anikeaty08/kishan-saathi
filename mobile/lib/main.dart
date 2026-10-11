import 'package:flutter/foundation.dart';
import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:shared_preferences/shared_preferences.dart';

import 'app/krishisathi_app.dart';
import 'core/config/app_config.dart';
import 'core/localization/app_strings.dart';
import 'core/network/api_client.dart';
import 'core/network/krishi_api.dart';
import 'core/network/token_store.dart';
import 'core/permissions/app_permission_service.dart';
import 'core/storage/private_local_store.dart';
import 'features/farm/data/farm_repository.dart';
import 'features/farm/data/location_repository.dart';
import 'features/farm/data/timeline_repository.dart';
import 'features/home/data/weather_repository.dart';
import 'features/profile/data/memory_repository.dart';
import 'features/profile/data/reminder_repository.dart';
import 'features/saathi/data/chat_repository.dart';
import 'features/saathi/data/voice_repository.dart';
import 'features/scan/data/diagnosis_repository.dart';
import 'features/scan/data/scan_queue_repository.dart';
import 'features/shared/presentation/app_controller.dart';

Future<void> main() async {
  WidgetsFlutterBinding.ensureInitialized();
  LicenseRegistry.addLicense(() async* {
    final license = await rootBundle.loadString('assets/fonts/Sora-OFL.txt');
    yield LicenseEntryWithLineBreaks(['Sora'], license);
  });
  await SystemChrome.setEnabledSystemUIMode(SystemUiMode.edgeToEdge);

  final AppConfig config;
  try {
    config = AppConfig.fromEnvironment();
  } on StateError catch (error) {
    // A misconfigured build must say why instead of closing on the splash.
    runApp(_StartupErrorApp(message: error.message));
    return;
  }
  final preferences = await SharedPreferences.getInstance();
  final tokenStore = SecureTokenStore();
  final apiClient = ApiClient(
    baseUri: config.apiBaseUri,
    tokenStore: tokenStore,
  );
  final api = KrishiApi(apiClient);
  final privateLocalStore = SecurePrivateLocalStore();
  final controller = AppController(
    config: config,
    preferences: preferences,
    tokenStore: tokenStore,
    apiClient: apiClient,
    farmRepository: FarmRepository(api),
    locationRepository: LocationRepository(api),
    chatRepository: ChatRepository(api),
    voiceRepository: VoiceRepository(api),
    diagnosisRepository: DiagnosisRepository(api),
    weatherRepository: WeatherRepository(api),
    reminderRepository: ReminderRepository(api),
    memoryRepository: MemoryRepository(api),
    timelineRepository: TimelineRepository(api),
    scanQueueRepository: ScanQueueRepository(
      preferences,
      privateLocalStore: privateLocalStore,
    ),
    privateLocalStore: privateLocalStore,
    permissionService: const DeviceAppPermissionService(),
  );
  await controller.initialize();
  await AppStrings.load(controller.locale);

  runApp(KrishiSathiApp(controller: controller));
}

class _StartupErrorApp extends StatelessWidget {
  const _StartupErrorApp({required this.message});

  final String message;

  @override
  Widget build(BuildContext context) {
    return MaterialApp(
      debugShowCheckedModeBanner: false,
      home: Scaffold(
        body: SafeArea(
          child: Padding(
            padding: const EdgeInsets.all(24),
            child: Column(
              mainAxisAlignment: MainAxisAlignment.center,
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                const Icon(Icons.error_outline, size: 40),
                const SizedBox(height: 16),
                Text(
                  'KrishiSathi could not start',
                  style: Theme.of(context).textTheme.headlineSmall,
                ),
                const SizedBox(height: 8),
                const Text(
                  'This build is misconfigured. Please install an updated version.',
                ),
                const SizedBox(height: 16),
                SelectableText(
                  message,
                  style: Theme.of(context).textTheme.bodySmall,
                ),
              ],
            ),
          ),
        ),
      ),
    );
  }
}
