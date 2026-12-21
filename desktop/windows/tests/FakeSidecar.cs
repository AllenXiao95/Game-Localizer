// Negative-path fixture, compiled only into an isolated copy of the desktop ZIP.
using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Net;
using System.Net.Sockets;
using System.Text;
using System.Threading;
using System.Web.Script.Serialization;

class FakeSidecar {
    static int Main(string[] args) {
        Console.OutputEncoding = new UTF8Encoding(false);
        string file = args[Array.IndexOf(args, "--config") + 1];
        string scenario = Path.GetFileNameWithoutExtension(file);
        if (Console.ReadLine() != "start") return 2;
        var listener = new TcpListener(IPAddress.Loopback, 0);
        listener.Start();
        var hello = new Dictionary<string, object> {
            {"protocol_version", 2}, {"pid", Process.GetCurrentProcess().Id},
            {"port", ((IPEndPoint)listener.LocalEndpoint).Port}, {"mode", "read_write"},
            {"session_token", new string('a', 64)},
            {"project_id", "qa-game"}, {"config_path", file}
        };
        var json = new JavaScriptSerializer();
        File.WriteAllText(file + ".receipt", json.Serialize(hello));
        if (scenario == "early") return 23;
        if (scenario == "timeout" || scenario == "close-during-startup") Thread.Sleep(60000);
        if (scenario == "version") hello["protocol_version"] = 7;
        if (scenario == "pid") hello["pid"] = 1;
        if (scenario == "project") hello["project_id"] = "other";
        if (scenario == "read-only") hello["mode"] = "read_only";
        Console.WriteLine(json.Serialize(hello));
        Console.Out.Flush();
        if (scenario == "exit-after-hello") return 25;
        if (scenario == "health") hello["project_id"] = "other";
        if (scenario == "health-version") hello["protocol_version"] = 8;
        if (scenario == "health-port") hello["port"] = 1;
        while (true) {
            using (var client = listener.AcceptTcpClient())
            using (var stream = client.GetStream()) {
                var reader = new StreamReader(stream);
                string request = reader.ReadLine();
                if (request == null) continue;
                while (!String.IsNullOrEmpty(reader.ReadLine())) {}
                bool health = request.StartsWith("GET /api/health ");
                bool closing = request.StartsWith("POST /_desktop/prepare-close ");
                if (!health && !closing) File.WriteAllText(file + ".loaded", "yes");
                if (health && scenario == "health-timeout") Thread.Sleep(30000);
                string body = health ? json.Serialize(hello) : closing ? "{\"ready\":true}" : "<html><body>QA Dashboard</body></html>";
                byte[] data = Encoding.UTF8.GetBytes(body);
                string headers = "HTTP/1.1 200 OK\r\nConnection: close\r\nContent-Type: " +
                    (health || closing ? "application/json" : "text/html") + "\r\nContent-Length: " + data.Length + "\r\n\r\n";
                byte[] head = Encoding.ASCII.GetBytes(headers);
                stream.Write(head, 0, head.Length);
                stream.Write(data, 0, data.Length);
                if (!health && scenario == "late-exit") { Thread.Sleep(250); return 24; }
            }
        }
    }
}
