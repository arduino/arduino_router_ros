#!/usr/bin/env python3

# Copyright (c) Arduino s.r.l. and/or its affiliated companies
# SPDX-License-Identifier: MPL-2.0

import array
import rclpy
import importlib
import threading

from msgpack import Timestamp

from rclpy.action import ActionClient, ActionServer, CancelResponse, GoalResponse
from rclpy.callback_groups import ReentrantCallbackGroup
from rclpy.executors import MultiThreadedExecutor
from rclpy.node import Node
from action_msgs.msg import GoalStatus
from builtin_interfaces.msg._time import Time
from arduino.router_bridge import Bridge

from arduino_router_ros.qos import qos_profile


class ArduinoProxy:
    def __init__(self, default_node_name="arduino_proxy"):
        self.node = Node(default_node_name)

        self.bridge = Bridge()
        if not self.bridge.connect(timeout=5):
            raise RuntimeError('Failed to connect to arduino-router.service')

        # Bridge endpoints
        self.bridge.provide("ros2/ready", self.ready)
        self.bridge.provide("ros2/node_reg", self.register_node)
        self.bridge.provide("ros2/reg", self.register_topic)
        self.bridge.provide("ros2/sub", self.subscribe)
        self.bridge.provide("ros2/pub", self.publish)
        self.bridge.provide("ros2/time", self.get_time)
        self.bridge.provide("ros2/reset", self.reset)
        self.bridge.provide("ros2/service_reg", self.register_service)
        self.bridge.provide("ros2/client_reg", self.register_client)
        self.bridge.provide("ros2/call_srv", self.call_service)
        self.bridge.provide("ros2/act_srv_reg", self.register_action_server)
        self.bridge.provide("ros2/act_srv_feedback", self.action_server_feedback)
        self.bridge.provide("ros2/act_srv_result", self.action_server_result)
        self.bridge.provide("ros2/act_cli_reg", self.register_action_client)
        self.bridge.provide("ros2/act_cli_send_goal", self.send_action_goal)
        self.bridge.provide("ros2/act_cli_cancel", self.cancel_action_goal)

        self.publishers = {}
        self.subscriptions = {}
        self.services = {}
        self.clients = {}
        self.action_servers = {}
        self.action_clients = {}
        self.publishers_id_counter = 0
        self.subscriptions_id_counter = 0
        self.services_id_counter = 0
        self.clients_id_counter = 0
        self.action_servers_id_counter = 0
        self.action_clients_id_counter = 0

    def _import_msg_type(self, type_str: str):
        """
        Dynamically imports a message type.
        Expects format: "std_msgs/msg/String" or "std_msgs/String"
        """

        type_str = type_str.replace('/msg/', '/')
        try:
            parts = type_str.split('/')
            module_path = f"{parts[0]}.msg"
            class_name = parts[1]
            module = importlib.import_module(module_path)
            return getattr(module, class_name)
        except Exception as e:
            self.node.get_logger().error(f"Failed to import {type_str}: {e}")
            return None

    def _import_srv_iface(self, iface_str: str):
        """
        Dynamically imports a service interface.
        Expects format: "example_interfaces/srv/AddTwoInts" or "example_interfaces/AddTwoInts"
        """

        iface_str = iface_str.replace('/srv/', '/')
        try:
            parts = iface_str.split('/')
            module_path = f"{parts[0]}.srv"
            iface_name = parts[1]
            module = importlib.import_module(module_path)
            return getattr(module, iface_name)
        except Exception as e:
            self.node.get_logger().error(f"Failed to import {iface_str}: {e}")
            return None

    def _import_action_iface(self, iface_str: str):
        """
        Dynamically imports an action interface.
        Expects format: "example_interfaces/action/Fibonacci" or "example_interfaces/Fibonacci"
        """
        iface_str = iface_str.replace('/action/', '/')
        try:
            parts = iface_str.split('/')
            module_path = f"{parts[0]}.action"
            iface_name = parts[1]
            module = importlib.import_module(module_path)
            return getattr(module, iface_name)
        except Exception as e:
            self.node.get_logger().error(f"Failed to import {iface_str}: {e}")
            return None

    def get_time(self) -> Timestamp:
        """
        Returns the current ROS 2 time as msgpack timestamp extension.
        :return:
        """

        time = self.node.get_clock().now()
        seconds, nanoseconds = time.seconds_nanoseconds()
        return Timestamp(seconds, nanoseconds)

    def ready(self):
        """
        Used to check proxy is online
        """
        return True

    def register_node(self, node_name: str) -> bool:
        """
        In ROS 2, we usually keep one Node, but we can update its
        effective identity or logging prefix.
        """
        self.node.get_logger().info(f"Remote side identified as logical node: {node_name}")
        return True

    def register_topic(self, topic_name: str, topic_type: str, qos_map: dict, time_mode: str) -> int:
        """
        Registers a topic with a specific type.
        Example topic_type: "std_msgs/msg/Int32"
        """
        MsgClass = self._import_msg_type(topic_type)
        if not MsgClass:
            raise ImportError(f"Failed to import {topic_type}")

        qos = qos_profile(qos_map)

        self.publishers_id_counter += 1
        current_id = self.publishers_id_counter

        pub = self.node.create_publisher(MsgClass, topic_name, qos)

        self.publishers[current_id] = {
            "publisher": pub,
            "type": MsgClass,
            "topic": topic_name,
            "time_mode": time_mode
        }

        return current_id

    def register_client(self, service_name: str, iface: str, time_mode: str) -> int:
        """
        Registers a client with specific I/O types.
        """

        IfaceClass = self._import_srv_iface(iface)
        if not IfaceClass:
            raise ImportError(f"Failed to import {iface}")

        client = self.node.create_client(IfaceClass, service_name)
        while not client.wait_for_service(timeout_sec=1.0):
            self.node.get_logger().info('service not available, waiting again...')
            return -1

        self.clients_id_counter += 1
        current_id = self.clients_id_counter

        self.clients[current_id] = {
            "client": client,
            "interface": IfaceClass,
            "interface_name": iface,
            "name": service_name,
            "time_mode": time_mode
        }

        return current_id

    def register_service(self, service_name: str, iface: str, time_mode: str) -> int:
        """
        Registers a service with specific I/O types.
        """

        IfaceClass = self._import_srv_iface(iface)
        IfaceClass_Response = self._import_srv_iface(iface + "_Response")
        if not IfaceClass:
            raise ImportError(f"Failed to import {iface}")
        if not IfaceClass_Response:
            raise ImportError(f"Failed to import {iface}_Response")

        self.services_id_counter += 1
        current_id = self.services_id_counter

        callback_name = f"{current_id}{service_name}"

        def srv_callback(request, response=None):
            try:
                req_dict = self._message_to_dict(request)
                self.node.get_logger().info(f"Received request: {request} -> {str(req_dict)}")
                response = self.bridge.call(callback_name, req_dict)
                return self._dict_to_message(IfaceClass_Response, response, time_mode=time_mode)
            except Exception as e:
                self.node.get_logger().error(f"Error in service callback: {e} {response if response else None}")
                return None

        service = self.node.create_service(IfaceClass, service_name, srv_callback)

        self.services[current_id] = {
            "service": service,
            "name": service_name
        }

        return current_id

    def subscribe(self, topic_name: str, topic_type: str) -> int:
        """
        Creates a ROS 2 subscription and sets up a bridge callback.
        """
        MsgClass = self._import_msg_type(topic_type)
        if not MsgClass:
            raise ImportError(f"Failed to import {topic_type}")

        self.subscriptions_id_counter += 1
        sub_id = self.subscriptions_id_counter

        bridge_method_name = f"{sub_id}{topic_name}"

        def ros_callback(msg):
            msg_dict = self._message_to_dict(msg)
            self.bridge.call(bridge_method_name, msg_dict)

        sub = self.node.create_subscription(
            MsgClass,
            topic_name,
            ros_callback,
            10 # QoS depth
        )

        self.subscriptions[sub_id] = {
            "subscription": sub,
            "type": MsgClass,
            "topic": topic_name
        }

        self.node.get_logger().info(f"Subscribed to {topic_name} [{topic_type}] with ID {sub_id}")

        return sub_id

    def reset(self) -> bool:
        """
        Resets all publishers, subscriptions, and actions created on the proxy node.
        """
        for pub_id, pub_info in list(self.publishers.items()):
            self.node.destroy_publisher(pub_info["publisher"])
        self.publishers.clear()

        for sub_id, sub_info in list(self.subscriptions.items()):
            self.node.destroy_subscription(sub_info["subscription"])
        self.subscriptions.clear()

        for srv_info in list(self.action_servers.values()):
            with srv_info["lock"]:
                srv_info["pending_goal_id"] = None
                for goal_entry in srv_info["goals"].values():
                    goal_entry["result_code"] = GoalStatus.STATUS_ABORTED
                    goal_entry["done"].set()
            srv_info["server"].destroy()
        self.action_servers.clear()

        for cli_info in list(self.action_clients.values()):
            with cli_info["lock"]:
                cli_info["goals"].clear()
            cli_info["client"].destroy()
        self.action_clients.clear()

        self.publishers_id_counter = 0
        self.subscriptions_id_counter = 0
        self.action_servers_id_counter = 0
        self.action_clients_id_counter = 0
        self.node.get_logger().info("Reset all publishers, subscriptions, and actions")
        return True

    def _message_to_dict(self, msg):
        """
        Helper to convert ROS 2 message fields into a dictionary
        that can be serialized via MsgPack.
        """
        d = {}
        for slot in msg.get_fields_and_field_types().keys():
            value = getattr(msg, slot)

            # convert memory-optimized array.array to lists before msgpack serializing
            if isinstance(value, array.array):
                if value.typecode == 'B':
                    d[slot] = value.tobytes()
                else:
                    d[slot] = value.tolist()
            elif hasattr(value, "get_fields_and_field_types"):
                d[slot] = self._message_to_dict(value)

            else:
                d[slot] = value
        return d

    def _dict_to_message(self, MsgClass, data_dict: dict | None, time_mode: str = ""):
        """
        Recursively converts a nested Python dictionary into an instantiated
        ROS 2 message object, matching nested fields to their required types.
        """
        if data_dict is None:
            return MsgClass()

        fields_and_types = MsgClass.get_fields_and_field_types()

        if MsgClass == Time:
            self.overwrite_time(data_dict, time_mode)

        init_kwargs = {}
        for field_name, value in data_dict.items():
            if field_name not in fields_and_types:
                continue

            if isinstance(value, dict):
                type_str = fields_and_types[field_name]

                # Strip out sequence/array wrappers if any are present in the type string
                if type_str.startswith('sequence<') or type_str.endswith('>'):
                    type_str = type_str.split('<')[-1].split('>')[0]

                SubMsgClass = self._import_msg_type(type_str.replace('::', '/'))
                if SubMsgClass:
                    init_kwargs[field_name] = self._dict_to_message(SubMsgClass, value, time_mode)
            else:
                # Primitive types or lists/arrays (like the covariance matrices) pass directly
                init_kwargs[field_name] = value

        return MsgClass(**init_kwargs)

    def overwrite_time(self, data_dict: dict, time_mode: str) -> None:
        if time_mode not in ["o", "overwrite"]:
            return

        has_sec = "sec" in data_dict
        has_nanosec = "nanosec" in data_dict

        if has_sec or has_nanosec:
            current_time = self.node.get_clock().now()
            seconds, nanoseconds = current_time.seconds_nanoseconds()

            if has_sec:
                data_dict["sec"] = seconds
            if has_nanosec:
                data_dict["nanosec"] = nanoseconds

    def publish(self, id_: int, message_data: dict) -> bool:
        """Uses the ID to find the publisher and send data."""
        pub_info = self.publishers.get(id_)
        if not pub_info:
            return False

        try:
            msg = self._dict_to_message(pub_info["type"], message_data, pub_info["time_mode"])
            pub_info["publisher"].publish(msg)
            return True
        except Exception as e:
            self.node.get_logger().error(f"Publish error on ID {id_}: {e}")
            return False

    def call_service(self, id_: int, request_data: dict, timeout: float = 5.0) -> dict:
        try:
            client_info = self.clients.get(id_)
            if not client_info:
                raise ValueError(f"Client with ID {id_} not found")

            iface = client_info["interface_name"]
            IfaceClass_Request = self._import_srv_iface(iface + "_Request")
            if not IfaceClass_Request:
                raise ImportError(f"Failed to import {iface}_Request")

            client = client_info["client"]
            if not client.wait_for_service(timeout_sec=1.0):
                raise TimeoutError(f"Service not available for client {id_}")

            request = self._dict_to_message(IfaceClass_Request, request_data)

            done = threading.Event()
            future = client.call_async(request)
            future.add_done_callback(lambda _: done.set())

            if not done.wait(timeout):
                future.cancel()
                raise TimeoutError(f"Service call on ID {id_} timed out after {timeout}s")

            if future.exception() is not None:
                raise future.exception()

            res = future.result()
        except Exception as e:
            self.node.get_logger().error(f"Service call error on ID {id_}: {e}")
            return {}

        self.node.get_logger().info(f"Service call on ID {id_} completed result = {res}")
        return self._message_to_dict(res)

    def register_action_server(self, action_name: str, iface: str, time_mode: str) -> int:
        ActionClass = self._import_action_iface(iface)
        if not ActionClass:
            raise ImportError(f"Failed to import {iface}")

        self.action_servers_id_counter += 1
        current_id = self.action_servers_id_counter
        goal_method = f"act_s/{current_id}/goal"
        cancel_method = f"act_s/{current_id}/cancel"

        srv_info = {
            "server": None,
            "action_class": ActionClass,
            "name": action_name,
            "time_mode": time_mode,
            "lock": threading.Lock(),
            "goal_id_counter": 0,
            "pending_goal_id": None,
            "goals": {},
            "uuid_to_goal_id": {},
        }

        def goal_callback(goal_request):
            with srv_info["lock"]:
                if srv_info["pending_goal_id"] is not None:
                    return GoalResponse.REJECT
                srv_info["goal_id_counter"] += 1
                goal_id = srv_info["goal_id_counter"]
                srv_info["pending_goal_id"] = goal_id
                srv_info["goals"][goal_id] = {
                    "goal_handle": None,
                    "done": threading.Event(),
                    "result_code": GoalStatus.STATUS_ABORTED,
                    "result_dict": {},
                }

            try:
                goal_dict = self._message_to_dict(goal_request)
                resp = self.bridge.call(goal_method, goal_id, goal_dict)
                if resp in (2, 3):  # ACCEPT_AND_EXECUTE / ACCEPT_AND_DEFER
                    return GoalResponse.ACCEPT
            except Exception as e:
                self.node.get_logger().error(f"Action goal callback error on ID {current_id}: {e}")

            with srv_info["lock"]:
                if srv_info["pending_goal_id"] == goal_id:
                    srv_info["pending_goal_id"] = None
                srv_info["goals"].pop(goal_id, None)
            return GoalResponse.REJECT

        def handle_accepted_callback(goal_handle):
            uuid_key = bytes(goal_handle.goal_id.uuid)
            with srv_info["lock"]:
                goal_id = srv_info["pending_goal_id"]
                srv_info["pending_goal_id"] = None
                goal_entry = srv_info["goals"].get(goal_id) if goal_id is not None else None
                if goal_entry is None:
                    self.node.get_logger().error(f"No pending goal_id for accepted goal on ID {current_id}")
                    goal_handle.abort()
                    return
                goal_entry["goal_handle"] = goal_handle
                srv_info["uuid_to_goal_id"][uuid_key] = goal_id
            goal_handle.execute()

        def cancel_callback(goal_handle):
            uuid_key = bytes(goal_handle.goal_id.uuid)
            with srv_info["lock"]:
                goal_id = srv_info["uuid_to_goal_id"].get(uuid_key)
            if goal_id is None:
                return CancelResponse.REJECT

            try:
                resp = self.bridge.call(cancel_method, goal_id)
                if resp == int(CancelResponse.ACCEPT):
                    return CancelResponse.ACCEPT
            except Exception as e:
                self.node.get_logger().error(f"Action cancel callback error on ID {current_id}: {e}")
            return CancelResponse.REJECT

        def execute_callback(goal_handle):
            uuid_key = bytes(goal_handle.goal_id.uuid)
            with srv_info["lock"]:
                goal_id = srv_info["uuid_to_goal_id"].get(uuid_key)
                goal_entry = srv_info["goals"].get(goal_id) if goal_id is not None else None

            if goal_entry is None:
                goal_handle.abort()
                return ActionClass.Result()

            goal_entry["done"].wait()

            with srv_info["lock"]:
                srv_info["goals"].pop(goal_id, None)
                srv_info["uuid_to_goal_id"].pop(uuid_key, None)

            code = goal_entry["result_code"]
            result_dict = goal_entry["result_dict"]

            if code == GoalStatus.STATUS_SUCCEEDED:
                goal_handle.succeed()
            elif code == GoalStatus.STATUS_CANCELED:
                try:
                    goal_handle.canceled()
                except Exception:
                    goal_handle.abort()
            else:
                goal_handle.abort()

            try:
                return self._dict_to_message(ActionClass.Result, result_dict, time_mode=time_mode)
            except Exception as e:
                self.node.get_logger().error(f"Action result decode error on ID {current_id}: {e}")
                return ActionClass.Result()

        server = ActionServer(
            self.node,
            ActionClass,
            action_name,
            execute_callback=execute_callback,
            goal_callback=goal_callback,
            handle_accepted_callback=handle_accepted_callback,
            cancel_callback=cancel_callback,
            callback_group=ReentrantCallbackGroup(),
        )
        srv_info["server"] = server
        self.action_servers[current_id] = srv_info
        return current_id

    def action_server_feedback(self, id_: int, goal_id: int, feedback_data: dict):
        srv_info = self.action_servers.get(id_)
        if not srv_info:
            return

        with srv_info["lock"]:
            goal_entry = srv_info["goals"].get(goal_id)
            goal_handle = goal_entry["goal_handle"] if goal_entry else None
        if goal_handle is None:
            return

        try:
            fb_msg = self._dict_to_message(
                srv_info["action_class"].Feedback, feedback_data, time_mode=srv_info["time_mode"]
            )
            goal_handle.publish_feedback(fb_msg)
        except Exception as e:
            self.node.get_logger().error(f"Action feedback error on ID {id_}: {e}")

    def action_server_result(self, id_: int, goal_id: int, code: int, result_data: dict):
        srv_info = self.action_servers.get(id_)
        if not srv_info:
            return

        with srv_info["lock"]:
            goal_entry = srv_info["goals"].get(goal_id)
            if not goal_entry:
                return
            goal_entry["result_code"] = code
            goal_entry["result_dict"] = result_data
            goal_entry["done"].set()

    def register_action_client(self, action_name: str, iface: str, time_mode: str) -> int:
        ActionClass = self._import_action_iface(iface)
        if not ActionClass:
            raise ImportError(f"Failed to import {iface}")

        self.action_clients_id_counter += 1
        current_id = self.action_clients_id_counter

        client = ActionClient(
            self.node,
            ActionClass,
            action_name,
            callback_group=ReentrantCallbackGroup(),
        )

        self.action_clients[current_id] = {
            "client": client,
            "action_class": ActionClass,
            "name": action_name,
            "time_mode": time_mode,
            "lock": threading.Lock(),
            "goals": {},
        }
        return current_id

    def send_action_goal(self, id_: int, goal_id: int, goal_data: dict) -> bool:
        cli_info = self.action_clients.get(id_)
        if not cli_info:
            return False

        client = cli_info["client"]
        if not client.wait_for_server(timeout_sec=1.0):
            self.node.get_logger().warning(f"Action server not available for client {id_}")
            return False

        try:
            goal_msg = self._dict_to_message(
                cli_info["action_class"].Goal, goal_data, time_mode=cli_info["time_mode"]
            )
        except Exception as e:
            self.node.get_logger().error(f"Action goal decode error on ID {id_}: {e}")
            return False

        with cli_info["lock"]:
            cli_info["goals"][goal_id] = {"handle": None}

        def feedback_callback(feedback_msg):
            try:
                fb_dict = self._message_to_dict(feedback_msg.feedback)
                self.bridge.notify(f"act_c/{id_}/feedback", goal_id, fb_dict)
            except Exception as e:
                self.node.get_logger().error(f"Action client feedback error on ID {id_}: {e}")

        def on_result(future):
            with cli_info["lock"]:
                cli_info["goals"].pop(goal_id, None)
            try:
                wrapped = future.result()
                res_dict = self._message_to_dict(wrapped.result)
                self.bridge.notify(f"act_c/{id_}/result", goal_id, int(wrapped.status), res_dict)
            except Exception as e:
                self.node.get_logger().error(f"Action client result error on ID {id_}: {e}")
                self.bridge.notify(f"act_c/{id_}/result", goal_id, int(GoalStatus.STATUS_ABORTED), {})

        def on_goal_response(future):
            try:
                goal_handle = future.result()
                if not goal_handle.accepted:
                    with cli_info["lock"]:
                        cli_info["goals"].pop(goal_id, None)
                    self.bridge.notify(f"act_c/{id_}/goal_resp", goal_id, False)
                    return

                with cli_info["lock"]:
                    entry = cli_info["goals"].get(goal_id)
                    if entry is not None:
                        entry["handle"] = goal_handle
                self.bridge.notify(f"act_c/{id_}/goal_resp", goal_id, True)
                result_future = goal_handle.get_result_async()
                result_future.add_done_callback(on_result)
            except Exception as e:
                with cli_info["lock"]:
                    cli_info["goals"].pop(goal_id, None)
                self.node.get_logger().error(f"Action goal response error on ID {id_}: {e}")
                self.bridge.notify(f"act_c/{id_}/goal_resp", goal_id, False)

        try:
            send_goal_future = client.send_goal_async(goal_msg, feedback_callback=feedback_callback)
            send_goal_future.add_done_callback(on_goal_response)
        except Exception as e:
            with cli_info["lock"]:
                cli_info["goals"].pop(goal_id, None)
            self.node.get_logger().error(f"Action send_goal error on ID {id_}: {e}")
            return False
        return True

    def cancel_action_goal(self, id_: int, goal_id: int, timeout: float = 5.0) -> int:
        cli_info = self.action_clients.get(id_)
        if not cli_info:
            return int(CancelResponse.REJECT)

        with cli_info["lock"]:
            goal_entry = cli_info["goals"].get(goal_id)
            goal_handle = goal_entry["handle"] if goal_entry else None

        if goal_handle is None:
            return int(CancelResponse.REJECT)

        try:
            done = threading.Event()
            cancel_future = goal_handle.cancel_goal_async()
            cancel_future.add_done_callback(lambda _: done.set())

            if not done.wait(timeout):
                return int(CancelResponse.REJECT)

            cancel_resp = cancel_future.result()
            if cancel_resp.return_code == 0 and len(cancel_resp.goals_canceling) > 0:
                return int(CancelResponse.ACCEPT)
        except Exception as e:
            self.node.get_logger().error(f"Action cancel error on ID {id_}: {e}")

        return int(CancelResponse.REJECT)


def main(args=None):
    rclpy.init(args=args)

    arduino_proxy = ArduinoProxy()

    executor = MultiThreadedExecutor()
    executor.add_node(arduino_proxy.node)
    try:
        executor.spin()
    finally:
        executor.shutdown()
        arduino_proxy.node.destroy_node()
        rclpy.shutdown()
