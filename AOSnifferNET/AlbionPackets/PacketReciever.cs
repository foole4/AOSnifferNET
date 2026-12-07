using PacketDotNet;
using SharpPcap;
using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Net;
using System.Net.NetworkInformation;
using System.Net.Sockets;
using System.Threading;

namespace AOSnifferNET
{
    class PacketReciever
    {
        readonly PacketHandler photonParser;
        readonly Thread photonThread;
        readonly HashSet<IPAddress> localAddresses;
        readonly HashSet<string> reportedGameDevices = new HashSet<string>();
        bool serverDetected = false;

        public PacketReciever()
        {
            this.photonParser = new PacketHandler();
            this.localAddresses = GetLocalIPv4Addresses();

            try
            {
                this.photonThread = new Thread(() => this.CreateListener()) { };
                this.photonThread.Start();
            }
            catch (Exception ea)
            {
                Console.WriteLine(ea.ToString());
            }
        }

        private static HashSet<IPAddress> GetLocalIPv4Addresses()
        {
            var addresses = new HashSet<IPAddress>(NetworkInterface.GetAllNetworkInterfaces()
                .Where(network => network.OperationalStatus == OperationalStatus.Up)
                .SelectMany(network => network.GetIPProperties().UnicastAddresses)
                .Select(unicast => unicast.Address)
                .Where(address => address.AddressFamily == AddressFamily.InterNetwork &&
                    !IPAddress.IsLoopback(address)));

            Console.WriteLine($"Local IPv4 addresses: {string.Join(", ", addresses)}");
            return addresses;
        }

        private void CreateListener()
        {
            List<ILiveDevice> devicesOpened = new List<ILiveDevice>();
            Console.WriteLine("Start Listening for Devices...");

            bool isLinux = File.Exists("/proc/sys/kernel/ostype");
            string[] virtualKeywords =
            {
                "loopback",
                "npcap",
                "vmware",
                "hyper-v",
                "vbox",
                "tap",
                "wan miniport",
                "wsl",
                "pseudo",
                "virtual",
                "bluetooth"
            };

            bool running = true;
            while (running)
            {
                try
                {
                    CaptureDeviceList.Instance.Refresh();
                    var allDevices = CaptureDeviceList.Instance;
                    if (allDevices.Count < 1)
                    {
                        throw new Exception("No interfaces found! Make sure NPcap is installed.");
                    }

                    foreach (ILiveDevice deviceSelected in allDevices)
                    {
                        if (string.IsNullOrEmpty(deviceSelected.Description))
                            continue;

                        string desc = deviceSelected.Description.ToLowerInvariant();
                        if (!isLinux)
                        {
                            //Console.WriteLine(deviceSelected.Description.ToLowerInvariant());
                            bool isVirtual = virtualKeywords.Any(k => desc.Contains(k));
                            if (isVirtual)
                                continue;
                        }
                        else
                        {
                            if (!desc.Contains("pseudo-device"))
                                continue;
                        }

                        if (devicesOpened.Contains(deviceSelected))
                            continue;

                        Console.WriteLine($"Open physical device: {deviceSelected.Description}");

                        deviceSelected.OnPacketArrival += PacketHandler;
                        deviceSelected.Open(DeviceModes.Promiscuous, 1);
                        deviceSelected.StartCapture();
                        devicesOpened.Add(deviceSelected);
                    }

                    Thread.Sleep(1000);
                }
                catch (Exception e)
                {
                    Console.WriteLine($"Error while listening for devices: {e.Message}");
                }

                Console.CancelKeyPress += (sender, e) =>
                {
                    Console.WriteLine("Ctrl+C or Ctrl+Break has been pressed. Performing closing tasks...");
                    StopDevices(devicesOpened);
                    running = false;
                    e.Cancel = true;
                };

                AppDomain.CurrentDomain.DomainUnload += (sender, e) =>
                {
                    Console.WriteLine("Managing SIGTERM. Performing closing tasks...");
                    StopDevices(devicesOpened);
                    running = false;
                    Console.WriteLine("Closure completed.");
                };
            }
        }

        private void StopDevices(List<ILiveDevice> devicesOpened)
        {
            foreach (ILiveDevice device in devicesOpened)
            {
                if (device != null && device.Started)
                {
                    device.StopCapture();
                    device.OnPacketArrival -= this.PacketHandler;
                    device.Close();
                }
            }
        }

        private void PacketHandler(object sender, PacketCapture e)
        {
            try
            {
                var raw = e.GetPacket();
                var packet = Packet.ParsePacket(raw.LinkLayerType, raw.Data);
                UdpPacket udp_packet = packet.Extract<UdpPacket>();

                if (udp_packet != null)
                {
                    if (udp_packet.ParentPacket is IPv4Packet ip_packet)
                    {
                        bool sourceIsLocal = this.localAddresses.Contains(ip_packet.SourceAddress);
                        if (!sourceIsLocal && !this.localAddresses.Contains(ip_packet.DestinationAddress))
                        {
                            return;
                        }

                        if (udp_packet.SourcePort == 5056 || udp_packet.DestinationPort == 5056)
                        {
                            var device = (ILiveDevice)sender;
                            lock (reportedGameDevices)
                            {
                                if (reportedGameDevices.Add(device.Name))
                                    Console.WriteLine($"Game UDP 5056 detected on: {device.Description}");
                            }

                            if (!serverDetected)
                            {
                                string gameServerIP = sourceIsLocal
                                    ? ip_packet.DestinationAddress.ToString()
                                    : ip_packet.SourceAddress.ToString();
                                Console.WriteLine(gameServerIP.ToString());
                                if (gameServerIP.StartsWith("5.188.125.") || gameServerIP.StartsWith("85.234.70.")) // Second one if inside avalonian roads
                                {
                                    Console.WriteLine("[ServerRegion][{\"server\":\"America\"}]");
                                    serverDetected = true;
                                }
                                else if (gameServerIP.StartsWith("5.45.187."))
                                {
                                    Console.WriteLine("[ServerRegion][{\"server\":\"Asia\"}]");
                                    serverDetected = true;
                                }
                                else if (gameServerIP.StartsWith("193.169.238."))
                                {
                                    Console.WriteLine("[ServerRegion][{\"server\":\"Europe\"}]");
                                    serverDetected = true;
                                }
                            }

                            this.photonParser.ReceivePacket(udp_packet.PayloadData);
                        }
                        else if (udp_packet.SourcePort == 5055 || udp_packet.DestinationPort == 5055)
                        {
                            if (ip_packet.SourceAddress.ToString() == "5.188.125.60" ||
                                ip_packet.SourceAddress.ToString() == "5.45.187.118")
                            {
                                var output = new StreamWriter(Console.OpenStandardOutput());
                                output.WriteLine("[onLogin][{\"status\":\"New Packet\"}]");
                                output.Flush();
                            }
                        }
                    }
                }
            }
            catch
            {
                return;
            }
        }
    }
}