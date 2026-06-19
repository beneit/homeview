import struct
import logging


MANUFACTURER_ID = 0x9999


def decode_ble_data(data):
    if MANUFACTURER_ID in data.manufacturer_data:
        raw_data = data.manufacturer_data[MANUFACTURER_ID]
        if len(raw_data) == 9:
            try:
                # Unpack the 9 bytes: < H (u16), B (u8), H (u16), h (s16), H (u16)
                data_tuple = struct.unpack('<HBHhH', raw_data)
    
                device_id = data_tuple[0]
                status_flags = data_tuple[1]
                battery_adc = data_tuple[2]
                temp_scaled = data_tuple[3]
                humid_scaled = data_tuple[4]
    
                # Decode flags
                sensor_ok = bool(status_flags & (1 << 0))
                batt_ok = bool(status_flags & (1 << 1))
    
                # Rescale temperature and humidity
                if sensor_ok:
                    temperature = temp_scaled / 100.0
                    humidity = humid_scaled / 100.0
                else:
                    temperature = None
                    humidity = None
                return {"device_id": device_id,
                        "sensor_ok": sensor_ok,
                        "batt_ok": batt_ok,
                        "Battery": battery_adc,
                        "Temperature": temperature,
                        "Humidity": humidity
                        }
    
            except struct.error:
                logging.error(f"Error unpacking data: {raw_data.hex()}")
