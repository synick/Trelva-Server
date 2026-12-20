// pico-dash Bluetooth battery bridge for Windows.
//
// Reads a battery's own BMS over Bluetooth LE and passes what it hears to the
// dashboard (POST /api/bms), which decodes it. For batteries with a Topband
// BMS, e.g. Enerdrive B-TEC: they stream a reading every ~2.8 s on
// characteristic FFE4 of service FFE0 once notifications are on. Nothing else
// is ever written to the battery.
//
// Every --interval seconds: connect, listen for --listen seconds, disconnect,
// so the battery's phone app can still connect in between (these batteries
// accept one connection at a time). Reads start --offset seconds into each
// interval by the clock (default 0: on the minute with --interval 60), so
// they stay clear of another device reading the same battery at its
// BMS_OFFSET_S (30), however long ago the bridge was started.
//
//   bms-bridge.exe --address 11:22:33:44:55:66 [--name "House battery"] [--id house]
//                  [--url http://127.0.0.1:8080/api/bms] [--interval 30] [--offset 0]
//                  [--listen 6] [--once]
//   bms-bridge.exe --scan      list nearby batteries that look like a Topband BMS
//
// Built by install-bms-bridge.ps1 with the C# compiler that ships with Windows.
using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Net;
using System.Text;
using System.Threading;
using Windows.Devices.Bluetooth;
using Windows.Devices.Bluetooth.Advertisement;
using Windows.Devices.Bluetooth.GenericAttributeProfile;
using Windows.Foundation;
using Windows.Storage.Streams;

public static class BmsBridge {
    static readonly Guid Svc = new Guid("0000ffe0-0000-1000-8000-00805f9b34fb");
    static readonly Guid Rx = new Guid("0000ffe4-0000-1000-8000-00805f9b34fb");
    const int FrameLen = 113;

    static string logPath;

    public static int Main(string[] args) {
        var a = ParseArgs(args);
        if (a.ContainsKey("scan")) return Scan(15);
        string address;
        if (!a.TryGetValue("address", out address)) {
            Console.Error.WriteLine("usage: bms-bridge.exe --address <battery MAC> [--name ..] [--id ..] [--url ..] [--interval 30] [--offset 0] [--listen 6] [--once]");
            return 1;
        }
        string name = Get(a, "name", "Battery"), id = Get(a, "id", ""), url = Get(a, "url", "http://127.0.0.1:8080/api/bms");
        int interval = int.Parse(Get(a, "interval", "30")), listen = int.Parse(Get(a, "listen", "6"));
        int offset = int.Parse(Get(a, "offset", "0"));
        if (interval < 1 || offset < 0 || offset >= interval) {
            Console.Error.WriteLine("--offset must be at least 0 and less than --interval");
            return 1;
        }
        bool once = a.ContainsKey("once");
        ulong mac = Convert.ToUInt64(address.Replace(":", "").Replace("-", ""), 16);

        var dir = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "pico-dash");
        Directory.CreateDirectory(dir);
        logPath = Path.Combine(dir, "bms-bridge.log");
        Log("start: " + address + " every " + interval + " s, " + offset + " s into each -> " + url);

        while (true) {
            if (!once) Thread.Sleep(UntilNextSlot(DateTime.UtcNow, interval, offset));
            string error = null;
            List<string> chunks = null;
            try {
                chunks = ReadOnce(mac, listen);
                if (chunks.Count == 0) error = "connected, but the battery sent nothing";
            } catch (Exception e) {
                error = Flatten(e);
            }
            var body = new StringBuilder("{");
            body.Append("\"id\":").Append(Json(id)).Append(",\"name\":").Append(Json(name))
                .Append(",\"address\":").Append(Json(address));
            if (error != null) body.Append(",\"error\":").Append(Json(error));
            else body.Append(",\"chunks\":[").Append(string.Join(",", chunks.Select(Json))).Append("]");
            body.Append("}");
            try {
                using (var wc = new WebClient()) {
                    wc.Headers[HttpRequestHeader.ContentType] = "application/json";
                    var reply = wc.UploadString(url, body.ToString());
                    Log((error ?? (chunks.Count + " chunks")) + " -> " + reply);
                }
            } catch (Exception e) {
                Log("couldn't reach the dashboard: " + Flatten(e) + (error != null ? " (read: " + error + ")" : ""));
            }
            if (once) return error == null ? 0 : 2;
        }
    }

    // Milliseconds from now to the next moment that is offset seconds into an
    // interval, counted from the Unix epoch (so 60 s intervals start on the
    // minute). A read that overruns its slot just waits for the next one.
    public static int UntilNextSlot(DateTime utcNow, int interval, int offset) {
        long now = (long)(utcNow - new DateTime(1970, 1, 1, 0, 0, 0, DateTimeKind.Utc)).TotalMilliseconds;
        long period = interval * 1000L, shift = offset * 1000L;
        long next = ((now - shift) / period + 1) * period + shift;
        return (int)(next - now);
    }

    // Listen to Bluetooth adverts (connects to nothing) and list what looks
    // like a Topband BMS: service FFE0 with manufacturer id 0 or 0xFFFF.
    static int Scan(int seconds) {
        var seen = new Dictionary<ulong, string[]>();   // address -> name, rssi, matches
        var w = new BluetoothLEAdvertisementWatcher();
        w.ScanningMode = BluetoothLEScanningMode.Active;
        w.Received += (s, e) => {
            lock (seen) {
                string[] d;
                if (!seen.TryGetValue(e.BluetoothAddress, out d)) { d = new[] { "", "-999", "" }; seen[e.BluetoothAddress] = d; }
                if (!string.IsNullOrEmpty(e.Advertisement.LocalName)) d[0] = e.Advertisement.LocalName;
                if (e.RawSignalStrengthInDBm > int.Parse(d[1])) d[1] = e.RawSignalStrengthInDBm.ToString();
                bool ffe0 = e.Advertisement.ServiceUuids.Contains(Svc);
                bool mfr = e.Advertisement.ManufacturerData.Any(m => m.CompanyId == 0 || m.CompanyId == 0xFFFF);
                if (ffe0 && mfr) d[2] = "yes";
                else if (ffe0 && d[2] == "") d[2] = "maybe";
            }
        };
        Console.WriteLine("Listening for " + seconds + " s...");
        w.Start();
        Thread.Sleep(seconds * 1000);
        w.Stop();
        int n = 0;
        lock (seen) {
            foreach (var kv in seen.Where(k => k.Value[2] != "").OrderByDescending(k => int.Parse(k.Value[1]))) {
                var mac = string.Join(":", Enumerable.Range(0, 6).Select(i => ((kv.Key >> (8 * (5 - i))) & 0xFF).ToString("X2")));
                Console.WriteLine(string.Format("{0}  signal {1} dBm  name '{2}'{3}", mac, kv.Value[1], kv.Value[0],
                    kv.Value[2] == "yes" ? "" : "  (service FFE0 only: may not be a battery)"));
                n++;
            }
        }
        Console.WriteLine(n == 0 ? "No battery found (heard " + seen.Count + " Bluetooth devices). Is it in range, and its app closed?"
                                 : "Use the address with install-bms-bridge.ps1 -Address ...");
        return n == 0 ? 2 : 0;
    }

    // Connect, subscribe, collect notifications, unsubscribe, disconnect.
    static List<string> ReadOnce(ulong mac, int listenSeconds) {
        var got = new List<string>();
        int bytes = 0;
        var dev = W(BluetoothLEDevice.FromBluetoothAddressAsync(mac));
        if (dev == null) throw new Exception("battery not found (out of range, or Bluetooth is off)");
        GattDeviceServicesResult svcs = null;
        try {
            for (int i = 1; i <= 3; i++) {
                svcs = W(dev.GetGattServicesForUuidAsync(Svc, BluetoothCacheMode.Uncached));
                if (svcs.Status == GattCommunicationStatus.Success && svcs.Services.Count > 0) break;
                Thread.Sleep(2000);
            }
            if (svcs.Status != GattCommunicationStatus.Success)
                throw new Exception("couldn't connect (" + svcs.Status + "); is the phone app connected to it?");
            if (svcs.Services.Count == 0) throw new Exception("the battery has no FFE0 service: not a Topband BMS?");
            var chars = W(svcs.Services[0].GetCharacteristicsForUuidAsync(Rx, BluetoothCacheMode.Uncached));
            var rx = chars.Characteristics.FirstOrDefault();
            if (rx == null) throw new Exception("no FFE4 characteristic: not a Topband BMS?");
            TypedEventHandler<GattCharacteristic, GattValueChangedEventArgs> onValue = (c, e) => {
                var r = DataReader.FromBuffer(e.CharacteristicValue);
                var b = new byte[e.CharacteristicValue.Length];
                r.ReadBytes(b);
                lock (got) { got.Add(BitConverter.ToString(b).Replace("-", "")); bytes += b.Length; }
            };
            rx.ValueChanged += onValue;
            var st = W(rx.WriteClientCharacteristicConfigurationDescriptorAsync(
                GattClientCharacteristicConfigurationDescriptorValue.Notify));
            if (st != GattCommunicationStatus.Success) throw new Exception("couldn't turn on notifications (" + st + ")");
            // Two readings' worth is enough; stop early once we have them.
            var until = DateTime.UtcNow.AddSeconds(listenSeconds);
            while (DateTime.UtcNow < until) {
                lock (got) { if (bytes >= 2 * FrameLen + 40) break; }
                Thread.Sleep(100);
            }
            try {
                W(rx.WriteClientCharacteristicConfigurationDescriptorAsync(
                    GattClientCharacteristicConfigurationDescriptorValue.None));
            } catch (Exception) { }
            rx.ValueChanged -= onValue;
        } finally {
            if (svcs != null) foreach (var s in svcs.Services) s.Dispose();
            dev.Dispose();
        }
        lock (got) return new List<string>(got);
    }

    // Wait for a WinRT async call without the SDK-only AsTask() helpers.
    static T W<T>(IAsyncOperation<T> op) {
        var until = DateTime.UtcNow.AddSeconds(20);
        while (op.Status == AsyncStatus.Started) {
            if (DateTime.UtcNow > until) { op.Cancel(); throw new TimeoutException("Bluetooth didn't answer in 20 s"); }
            Thread.Sleep(20);
        }
        if (op.Status != AsyncStatus.Completed) throw new Exception("Bluetooth call " + op.Status + ": " + op.ErrorCode);
        return op.GetResults();
    }

    static Dictionary<string, string> ParseArgs(string[] args) {
        var d = new Dictionary<string, string>();
        for (int i = 0; i < args.Length; i++) {
            if (!args[i].StartsWith("--")) continue;
            var k = args[i].Substring(2);
            if (i + 1 < args.Length && !args[i + 1].StartsWith("--")) d[k] = args[++i]; else d[k] = "";
        }
        return d;
    }

    static string Get(Dictionary<string, string> d, string k, string def) { string v; return d.TryGetValue(k, out v) && v != "" ? v : def; }

    static string Flatten(Exception e) {
        while (e is AggregateException && e.InnerException != null) e = e.InnerException;
        return e.Message.Replace("\r", " ").Replace("\n", " ").Trim();
    }

    static string Json(string s) {
        var sb = new StringBuilder("\"");
        foreach (var c in s ?? "") {
            if (c == '"' || c == '\\') sb.Append('\\').Append(c);
            else if (c < 0x20) sb.Append("\\u").Append(((int)c).ToString("x4"));
            else sb.Append(c);
        }
        return sb.Append('"').ToString();
    }

    static void Log(string msg) {
        var line = DateTime.Now.ToString("yyyy-MM-dd HH:mm:ss") + "  " + msg;
        Console.WriteLine(line);
        try {
            if (File.Exists(logPath) && new FileInfo(logPath).Length > 1000000) File.Delete(logPath);
            File.AppendAllText(logPath, line + Environment.NewLine);
        } catch (IOException) { }
    }
}
