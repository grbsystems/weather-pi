sudo cp dht-22.service /etc/systemd/system/dht-22.service
sudo systemctl daemon-reexec
sudo systemctl daemon-reload

sudo systemctl enable dht-22.service
sudo systemctl start dht-22.service

